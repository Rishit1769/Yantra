# Harness guide

YANTRA is a local coding-agent harness. It runs in your own processes, works inside a workspace folder, and records each session to a transcript. This guide covers the `yantra` command, configuration, modes, headless runs, MCP and the sandbox.

YANTRA is not published on PyPI. Install it from a clone:

```bash
git clone https://github.com/Rishit1769/Yantra.git
cd Yantra
uv tool install .
# or: pipx install .
```

The CLI requires Python 3.12 or newer.

## Start the terminal UI

Run `yantra` in your project folder:

```bash
cd your-project
yantra
```

Options for the default UI:

- `--workspace PATH`: workspace folder (default: current folder).
- `--model PROVIDER/MODEL`: model to use for this session.
- `--mode ask|auto-edit|plan|full`: approval mode for this session.
- `--continue`: open the newest saved session for this folder.
- `--resume ID`: open a saved session by UUID.

The terminal UI needs a terminal on both stdin and stdout. When either is not a terminal, `yantra` prints a message pointing to `yantra run` and exits with status 2.

`yantra tui` opens the same UI. `yantra tui --line` keeps the older line-mode UI over the local runtime service; that mode accepts `--run-id` and `--session` together, plus `--model` and `--account`.

## Headless one-turn run

`yantra run "objective"` runs one turn in the current process. It does not start or contact a runtime service.

```bash
yantra run "fix the failing test in src/app.py"
```

Options:

- `--model PROVIDER/MODEL`: model for this turn.
- `--mode ask|auto-edit|plan|full`: approval mode for this turn.
- `--workspace PATH`: workspace folder (default: current folder).
- `--resume ID`: continue a saved session by UUID.
- `--json`: write one JSON object per app event on stdout.
- `--yes`: approve approval requests during this run.

Assistant text goes to stdout. Tool lines and notices go to stderr. Piped stdin is added to the objective:

```bash
git diff | yantra run "summarize this change"
```

Headless runs cannot ask a person for approval. Without `--yes`, every approval request is denied and explained on stderr. With `--yes`, each request is approved inside this run and the exact approved command or arguments are printed on stderr.

Exit codes:

- `0`: the turn succeeded.
- `1`: the turn failed.
- `2`: usage or setup error.
- `130`: interrupted with Ctrl+C.

### JSON event stream

With `--json`, stdout contains only JSON lines. Each line is one app event with a `type` field: `text_delta`, `reasoning_delta`, `tool_started`, `tool_finished`, `approval_needed`, `approval_closed`, `notice` or `turn_finished`. Approval explanations still go to stderr.

## Modes

- `ask`: read, glob and grep run freely. File writes, shell commands and MCP calls need approval.
- `auto-edit`: file writes run automatically. Shell commands and MCP calls need approval.
- `plan`: only read, glob and grep are offered. Write, shell and MCP tools are disabled.
- `full`: all configured tools run without interactive approval.

## Configuration

`yantra init` asks for a provider, the name of the environment variable that holds the API key, and a model. It writes `~/.config/yantra/config.toml` (or `$XDG_CONFIG_HOME/yantra/config.toml`) with mode 0600. It never asks for or stores the key itself. If the file exists, it asks before replacing it.

Example config:

```toml
model = "openai/gpt-4o-mini"
mode = "ask"

[providers.openai]
api_key_env = "OPENAI_API_KEY"
```

Built-in providers are `ollama`, `openai`, `anthropic`, `gemini`, `openrouter`, `deepseek`, `opencode-zen` and `opencode-go`. Custom OpenAI-compatible providers use `kind = "openai-compatible"` with `base_url` and optional `allow_private_network`.

A project may contain `.yantra/config.toml`. It can only set `model`, `context_window` and lower existing limits. Attempts to set `mode`, `sandbox`, `providers` or `mcp`, or to raise a limit, are ignored with a warning printed to stderr. This prevents a cloned repository from loosening safety or starting programs.

`yantra config` prints merged settings with the source of each key. Secrets are not printed: MCP environment values and secret-like fields are redacted, and only environment variable names are shown. `yantra sessions` lists saved sessions for the current workspace (or `--workspace PATH`).

## Doctor

`yantra doctor` checks Python, required dependencies, optional extras, runtime service discovery, provider readiness (environment or keyring presence only, no network), whether a model is set, and the shell sandbox status. `--check-ollama` makes one bounded request to `127.0.0.1:11434/api/tags`; without it nothing is probed.

## Sandbox

The shell tool runs through `LocalSandbox`. On Linux it uses bubblewrap (`bwrap`) with a read-only root, a private `/tmp`, the workspace bound read-write, a new PID namespace and hidden credential directories. Network access follows the `sandbox.network` setting. If `bwrap` is missing or the probe fails, the shell tool reports the sandbox as unavailable.

What the sandbox does not do:

- Your home folder stays readable, except common secret folders such as `~/.ssh`, `~/.aws` and `~/.config/yantra`. Secrets kept elsewhere can be read.
- With `sandbox.network = true` a command can reach the internet, services on `localhost`, and "abstract" local sockets such as the X11 display. Set `network = false` to close all three.
- A command can change anything inside the workspace, including `.git/hooks` and scripts you run later.
- MCP servers and the file tools run outside this sandbox. The file tools refuse paths outside the workspace.

On macOS the Seatbelt (`sandbox-exec`) backend is implemented but untested. Windows is not supported yet: safe file access and session files need features that Yantra only has on Linux and macOS. Use WSL.

## MCP

Configure MCP servers in the global config file:

```toml
[mcp.files]
command = ["npx", "-y", "@modelcontextprotocol/server-filesystem", "."]

[mcp.docs]
url = "https://mcp.example.test/mcp"
bearer_env = "DOCS_MCP_TOKEN"
```

Each server sets exactly one of `command` or `url`. `command = "npx"` with `args = ["-y", "..."]` works too. `enabled = false` disables a server. MCP tools are exposed as `<server>__<tool>`. A server that fails to start produces a warning notice and its tools are not offered.

## Sessions and transcripts

Sessions are stored under `~/.local/share/yantra/sessions` (or `$XDG_DATA_HOME/yantra/sessions`) as append-only JSONL files with mode 0600. A session is locked while open in one process. Resuming repairs incomplete tool calls in history without rerunning them: a tool that started gets an explicit outcome-unknown error, and a tool that never started gets a not-run error.

## Service-backed commands

The older service-backed commands are still available. `yantra service-run` has the original service `run` flags (`--model`, `--objective`, `--session`, `--max-steps`, `--max-tool-calls`, `--timeout`). Other commands such as `status`, `cancel`, `events`, `approvals`, `connect`, `remote` and `inspect` are unchanged and never start a background service.

## Honest limits

YANTRA is pre-1.0 and its API is experimental. Live provider compatibility is limited to the documented provider matrix; mocked tests do not prove live support. Approvals and replay protection are process-local. Usage and cost budgets are not hard spending ceilings. The macOS Seatbelt sandbox is untested and Windows is not supported. MCP servers run as configured and are bounded by their timeout and tool-name limits, not by an OS sandbox.
