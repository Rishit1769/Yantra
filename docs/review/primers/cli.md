# cli domain primer
- Entry: src/yantra/cli.py (argparse catalogue), cli_runtime.py (service adapters plus the ServiceClient Protocol used by test fakes), cli_events.py (redacting allowlist renderers), src/yantra/tui/app.py (stdlib line-mode TUI, injectable IO and client).
- All lifecycle commands go through RuntimeServiceClient discovery. No service means a non-zero exit, and the CLI never auto-starts one.
- Approve/deny requires a 64-hex digest. There are no secret argv flags (tests assert this).
- Optional service capabilities are injected into RuntimeService: account registry/vault/providers/id-token verifier and a pairing service. When one is missing, the service returns UnknownMethodError and the CLI shows a clear error.
- Connect flow: the CLI starts LoopbackCallbackServer (it closes itself after the callback), passes redirect_uri to accounts.begin_connect, waits, then calls accounts.complete_connect. `--manual` pastes the URL via getpass. Code/state are never printed.
- Tests: tests/unit/test_v1_cli_catalogue.py, test_v1_cli_commands.py, test_v1_tui.py, test_v1_runtime_service.py.
- The worker runner often ends with exit=130 after producing complete work. Review the diff and don't trust the exit code.
