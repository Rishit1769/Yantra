# YANTRA v1 external evidence register

Status as of 2026-12-23. Hosted OS/Python results are in
[stage1-cross-platform-validation.md](stage1-cross-platform-validation.md). This register tracks the release obligations in
dream_build.md A.4/A.5, §29.2, §29.3, §29.7 and §29.8. The repository alone
cannot satisfy them: each needs owner-provided hosts, accounts, keys or
decisions. Nothing here is claimed as verified until the listed evidence
exists.

## Verified locally (macOS arm64, Python 3.12)

| Area | Evidence | Command |
|---|---|---|
| Clean install (wheel + sdist, offline) | `--version`, `doctor`, deterministic `quickstart` pass outside the checkout | `uv run python scripts/verify_clean_install.py` |
| SBOM / licenses / checksums / provenance | CycloneDX 1.5 (40 components), 0 unknown licenses, unsigned | `uv run python scripts/generate_release_inventory.py --dist <dir> --out <dir>` |
| §29.3 initial core targets | idle RSS, active single-agent RSS, idle CPU, warm CLI, cold start, zero mandatory services, SQLite commit p95, WAL: all pass on this host only | `uv run python -m yantra.devtools.benchmark run --profile initial --out <dir>` then `compare --require …` |
| Linux x86_64 and ARM64, Python 3.12 / 3.13 / 3.14 | Hosted tests, static checks and clean wheel+sdist install pass on `e6f4675` | CI run 51265911210 |
| Optional PostgreSQL service | live disposable-fixture run, Node and Python parity | `bash scripts/verify-postgres-fixture.sh` |

## Pending external evidence (owner action required)

| Item (spec) | What is needed | Why it cannot be produced here |
|---|---|---|
| OS/Python matrix (§29.1, §29.2) | A green macOS ARM64 and Windows x86_64 run | Hosted runs exist and fail: one timing bound on macOS; Windows durable storage is unsupported (owner decisions D1, D2 in the Stage 1 report) |
| Platform isolation (A.4 Isolation, §9.2) | Backend choice per OS plus adversarial/teardown tests on real backends | Needs provisioned hosts with each isolation primitive; mock evidence does not clear AC-F06 |
| Desktop toolkit (A.4 Desktop, §23.2) | Tauri/webview vs alternatives benchmark, signing, accessibility | No Rust toolchain on this host; the harness is `scripts/desktop_toolkit_benchmark.py` |
| Google Workspace / Gmail / Calendar (A.4) | OAuth client registration, agent classification, tool grants, quota/billing plan, live tests on intended accounts | Needs owner Google Cloud project and accounts |
| Microsoft Graph / Entra (A.4) | Delegated app registration, personal/work consent, tenant restrictions | Needs owner Entra tenant |
| Official bot relay (A.4) | Telegram/Discord bot registration, hosting capacity/cost, abuse handling, key rotation, privacy review | Needs owner bot tokens, hosting and decisions |
| Provider APIs (A.4) | Verified endpoints, auth and subscription entitlement per provider | Needs owner provider credentials |
| Extended performance (§29.7) | 10-trial cold/warm, 30 min active, 24 h soak, 2–24+ GB hosts, VM/container, competing load | Needs the target host fleet and wall-clock time |
| Signing and notarization (§29.8) | Protected release keys and platform signing/notarization | Needs owner keys; signing is never simulated |
| Vulnerability scan (§29.8) | Owner acceptance of `uv audit` as the scanner of record | It runs in CI and is clean on `e6f4675`; the command is experimental in uv |
| v1.0.0 version and release (AGENTS.md §13) | Version bump, tag, publication | Releases require separate owner authorization |
