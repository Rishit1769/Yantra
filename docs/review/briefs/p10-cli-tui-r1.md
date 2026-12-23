FORCE-Task: T-F15-cli-tui
FORCE-Domain: cli

# Goal
Repository: /Users/rishitsingh/Coding /Yantra (note the space in the path). Implement the YANTRA v1 CLI command catalogue and a line-mode TUI as thin adapters over the existing SDK (`src/yantra/sdk/runtime.py`) and runtime service client (`src/yantra/runtime/service/client.py`). Spec anchors: dream_build.md sections 23.4, 23.5 and 23.5.1 (lines ~3986-4036). Do not edit dream_build.md.

# Decisions already made
- Keep existing commands (`doctor`, `providers`, `models`, `quickstart`, `--version`) working; existing tests in tests/unit/test_cli.py and test_smoke_cli.py must keep passing.
- Add subcommands: `run`, `status`, `cancel`, `events` (cursor paging: `--after <cursor>`, `--limit`), `approvals list|show|approve|deny` (approve/deny takes the proposal id and expected digest; never accepts secrets as argv), `connect <gmail|outlook|google-calendar|microsoft-calendar>|list|disconnect|reauthorize`, `remote pair <telegram|discord>|list|revoke|status`, `tui`. Commands that need the runtime connect through RuntimeServiceClient via discovery; if no service is running, print a clear non-zero error. Do not start background services without consent.
- `connect`/`remote pair` that need a browser/OAuth or secrets must use trusted prompts (getpass) or the existing account/pairing modules; never take tokens via flags; never print credentials. If wiring a real flow is out of reach, the command must report "requires runtime service" honestly rather than fake success.
- `doctor` gains a redacted configuration/capability-readiness section (optional extras installed?, storage mode, service discovered?) with no network and no paid inference by default.
- `quickstart` remains offline deterministic model-tool-model cycle.
- TUI: new package `src/yantra/tui/` with a line-mode (stdlib only, no new deps) loop: shows active model/account/session/host/storage mode, status labels (queued, running, waiting approval, completed, partial, cancelled, outcome unknown), live redacted event stream with cursor reconnect + dedup, approvals preview/approve/deny, cancel. Must be testable with injected input/output streams and a fake client.
- Rendering events: never print unrestricted raw payloads; render through a redaction/allowlist helper. Stream deltas are not completion; unknown outcomes preserved and labelled.
- Optional-dependency modules must use lazy `importlib.import_module` so default-env pyright passes.

# Code map
src/yantra/cli.py, src/yantra/sdk/runtime.py, src/yantra/runtime/service/{client,discovery,server}.py, src/yantra/observability/streams.py, src/yantra/accounts/, src/yantra/remote/.

# Scope (allowed files)
src/yantra/cli.py, src/yantra/cli_*.py (new helpers allowed), src/yantra/tui/**, tests/unit/test_v1_cli_*.py, tests/unit/test_v1_tui*.py, docs/ (CLI/TUI docs, mark Implemented vs Planned honestly). Nothing else.

# Red first
Write tests first: argparse catalogue; status/cancel/events via a fake service client; approvals deny-by-default and digest required; no secret argv flags exist; doctor output has no secret values and makes no network calls (monkeypatch httpx to fail); TUI reconnect dedup by cursor and unknown-outcome label; event redaction.

# Checks
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q tests/unit -k "cli or tui" && uv run pytest -q

# Parity
Same policy/approval path as SDK: CLI/TUI must call the same client methods (resolve_approval with expected digest) — no bypass.

# Reply
Summary of files, test counts, any deviations, and LANE NOTES (durable facts for the cli primer). Do not commit.
