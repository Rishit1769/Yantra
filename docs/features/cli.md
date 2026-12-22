# Developer CLI

YANTRA provides a standard-library `argparse` developer CLI named `yantra`.
The existing `yantra-smoke` command remains available and backward compatible
for gateway-level smoke tests. Neither command installs services or starts a
background process.

## Commands

| Command | Network behavior | Result |
|---|---|---|
| `yantra --version` | None | Prints installed package version. |
| `yantra --help` | None | Lists commands and their usage. |
| `yantra doctor` | None | Checks Python, installed runtime distributions, and presence of default provider environment credentials without revealing values. |
| `yantra doctor --check-ollama` | Bounded loopback request only | Checks `http://127.0.0.1:11434/api/tags`; Ollama remains optional. |
| `yantra providers` | None | Lists CLI smoke providers and whether default credential variables are configured. |
| `yantra models` | None | Lists available CLI smoke providers and explains live discovery is opt-in. |
| `yantra models PROVIDER` | None | Confirms no request was made and prompts for `--live`. |
| `yantra models PROVIDER --live` | Live provider catalog request | Lists catalog models; does not run inference. |
| `yantra quickstart` | None | Runs a deterministic model → tool → model example using an in-process mock. |

`doctor` exits nonzero only for a Python-version or required-runtime-dependency
problem. Missing optional provider configuration and unavailable Ollama are
reported as optional conditions, not package installation failures. The
Ollama request uses a short timeout, `trust_env=False`, no credentials, and a
loopback-only URL.

The CLI smoke registry currently includes Ollama, OpenCode Zen, and OpenCode
Go. The SDK also exposes additional provider adapters, but those are not
automatically registered in this CLI. Catalog availability does not establish
account entitlement or model support.

## Offline quickstart

After installing a wheel or source archive into an environment, run:

```sh
yantra quickstart
```

It displays the mock model's tool proposal, the typed local calculator result,
and final model response. It uses the same bounded agent engine and explicit
tool registry as the SDK example; no API key, network, database, or provider
service is used. Tools proposed by an actual model are untrusted: this example
only registers and authorizes one local, read-only calculator.

## Legacy gateway smoke CLI

`yantra-smoke` remains the lower-level gateway diagnostic interface:

```sh
yantra-smoke --help
yantra-smoke offline
yantra-smoke providers
yantra-smoke models ollama
```

In the legacy smoke CLI, `models PROVIDER` already means a live catalog
request. The newer `yantra models` command requires explicit `--live` to make
that request. `yantra-smoke complete PROVIDER/MODEL` performs live inference;
OpenCode requires `--allow-billable`. Tool-call mode displays normalized
proposals and never executes them. See the [gateway smoke guide](../development/smoke-testing.md)
for provider limitations, token controls, and platform instructions.

## Compatibility and security

The `yantra` entry point is additive; `yantra-smoke` and its existing flags
remain available. CLI output does not include credential values or provider
reasoning. `doctor` checks only the default environment references and does
not query the keyring. Live model discovery is explicit and separate from
inference. Neither CLI makes YANTRA an OS sandbox: the Python host remains
trusted, and filesystem/network access are not isolated.

The API and CLI are pre-1.0 developer-preview interfaces and may change.
See the [stability policy](../development/developer-preview-policy.md),
[installation guide](../getting-started/installation.md), and
[troubleshooting guide](../getting-started/troubleshooting.md).

## v1 command catalogue (YANTRA v1 F15)

Status: **Implemented** for `run`, `status`, `cancel`, `events --after/--limit`,
`approvals list|show|approve|deny`, `connect …`, `remote …` and `tui`. These
commands talk to the local runtime service through discovery and the
authenticated IPC client. They use the same client methods as the SDK, so policy
and approval behaviour are identical. If no service is running, they exit
non-zero. They never start a background service. Approve/deny requires the
proposal digest. No command takes secrets as arguments. Events and approvals are
printed through a redacting allowlist, never as raw payloads.

`connect` and `remote` require the optional capabilities to be configured on the
runtime service:

| Command | Runtime service method | Behavior |
|---|---|---|
| `yantra connect PROVIDER [--manual]` | `accounts.begin_connect`, `accounts.complete_connect` | Opens a one-shot loopback HTTP listener on `127.0.0.1` (ephemeral port), starts the existing PKCE loopback authorization with that concrete redirect URI, prints only the public authorization URL and opaque attempt id, waits up to a bounded timeout for one browser callback, and completes the binding through the service. `--manual` skips the listener and prompts for the redirected URL via a non-echoing `getpass` prompt instead. |
| `yantra connect list` | `accounts.list` | Lists owner-scoped accounts with an allowlisted scalar projection. |
| `yantra connect disconnect ACCOUNT` | `accounts.disconnect` | Disconnects through the account binding registry, revoking local access, cancelling pending approvals and deleting the stored token record. |
| `yantra connect reauthorize ACCOUNT [--manual]` | `accounts.reauthorize`, `accounts.complete_connect` | Starts a fresh authorization URL for an existing account binding and completes it the same way as `connect PROVIDER`. |
| `yantra remote pair CHANNEL` | `remote.begin_pair` | Creates a short single-use pairing code from the host pairing authority. |
| `yantra remote list` | `remote.list` | Lists owner-scoped remote bindings. |
| `yantra remote revoke BINDING` | `remote.revoke` | Revokes through the pairing authority so host revocation callbacks run. |
| `yantra remote status [BINDING]` | `remote.status` | Shows redacted binding state and offline/online state. |

The runtime service reports an unknown/unconfigured capability as a typed error
and the CLI exits non-zero with a clear message. Account authorization results
never include verifier or token material, remote pairing results print only the
short code, and credentials are never accepted on argv or printed. The
`accounts.complete_connect` method requires the runtime service to be
configured with an account registry, token vault, ID-token verifier and HTTP
client; when any of these is absent it returns the same "not configured" error.
Pending attempts are single-use and expired attempts are rejected. The
authorization code and callback state are forwarded only over the authenticated
local IPC channel and are never printed or logged by the CLI. `--manual` reads
the redirected URL with `getpass` so it is not echoed to the terminal.

`doctor` also prints redacted capability readiness: optional extras, storage
mode and service discovery. It makes no network calls and runs no paid
inference.

`yantra tui` is a stdlib line-mode interface. It shows run status labels and a
live redacted event stream with cursor reconnect and deduplication. It also
supports approval preview/approve/deny and cancel.
