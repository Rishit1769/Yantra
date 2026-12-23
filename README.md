# YANTRA (यन्त्र)

YANTRA is a local terminal coding agent and the harness around it. It reads and edits files in your workspace, runs shell commands, calls MCP tools, and records every session to a transcript. It works with any supported model provider and runs entirely in your own processes.

## Install

YANTRA is not on PyPI. Clone the repository and install it from the checkout:

```bash
git clone https://github.com/Rishit1769/Yantra.git
cd Yantra
uv tool install .
# or: pipx install .
```

## First run

```bash
yantra init
cd your-project
yantra
```

`yantra init` asks for a provider, the name of the environment variable that holds your key, and a model. It writes `~/.config/yantra/config.toml` with mode 0600 and never asks for or stores the key itself. Export that variable in your shell. `yantra doctor` checks your install, provider readiness, model and sandbox. `yantra sessions` lists saved sessions and `yantra config` prints merged settings with their sources.

![Yantra terminal UI](docs/assets/tui.svg)

## Modes

- `ask`: reads and searches freely; edits, shell and MCP calls need approval.
- `auto-edit`: edits files automatically; shell and MCP calls need approval.
- `plan`: read-only; write, shell and MCP tools are disabled.
- `full`: all tools run without interactive approval.

For one headless turn use `yantra run "objective"` (`--yes` approves requests, `--json` prints one JSON object per event). `yantra tui --line` keeps the older line-mode UI. See the [harness guide](docs/guides/harness.md) for the full reference.

## Sandbox

The shell tool is confined to the workspace on Linux with bubblewrap (`bwrap`). The macOS Seatbelt backend is implemented but untested. Windows is not supported yet; use WSL.

## MCP

Add MCP servers in `~/.config/yantra/config.toml`:

```toml
[mcp.files]
command = ["npx", "-y", "@modelcontextprotocol/server-filesystem", "."]
```

MCP tools are exposed as `<server>__<tool>`.

## Honest limits

YANTRA is pre-1.0 and its API is experimental. Live provider compatibility is limited to the evidence in the provider matrix; mocked tests do not prove live support. Approvals are process-local, budgets are not hard spending ceilings, and sandbox and MCP boundaries have the limits described in the guide.

## Library

**Build Agents. Connect Models. Own the Execution.**

YANTRA is a model-agnostic AI agent harness and orchestration framework intended for open-source development. Its architecture aims to give developers explicit control over agent execution, tools, skills, state, persistence, security policy, and observability without binding the framework to one model vendor or application.

> **Status:** YANTRA-001 through YANTRA-004 implement the typed core, model gateway, bounded agent loop, exact-scope tool authorization, trusted approval flow, and optional restricted worker subprocess. The API is experimental and pre-1.0; `0.2.0` remains an unreleased developer-preview candidate. RR-003's hosted Actions run [39114896871](https://github.com/Rishit1769/Yantra/actions/runs/39114896871) passed all nine Ubuntu/macOS/Windows and Python 3.12/3.13/3.14 jobs on commit `2f07ec9`. RR-004 has freshly built and installed the wheel and sdist, verified an external offline model-tool-model consumer, and passed the local test and package checks. The RR-004 report records the exact evidence and final recommendation; it does not authorize a release. Tool subprocesses are not OS-sandboxed, do not guarantee descendant cleanup, and have no OS resource quotas. Approval replay protection is process-local, and usage/cost budgets are not hard spending ceilings. See the [RR-004 release-readiness audit](docs/development/yantra-release-readiness-rr004.md), [RR-003 CI closure](docs/development/yantra-rr003-windows-ci-test-hang.md), [YANTRA-004 engineering closure](docs/development/yantra-004-engineering-closure.md), [offline agent quickstart](docs/guides/agent-quickstart.md), [secure tool runtime](docs/security/secure-tool-runtime.md), [provider verification matrix](docs/features/provider-verification.md), [release notes](docs/releases/v0.2.0-release-notes.md), and [release audit](docs/releases/v0.2.0-release-audit.md).

## Why a harness?

An agent harness is the infrastructure around a model-driven loop: it assembles context, requests model output, validates and authorizes actions, executes tools, records state transitions, and decides whether to continue, suspend, or finish. Models provide inference; the harness owns execution policy and effects.

Applications commonly rebuild this boundary, leaving inconsistent provider behavior, hidden tool permissions, weak recovery, and opaque execution history. YANTRA's engineering philosophy is explicit contracts, asynchronous typed interfaces, replaceable components, least privilege, durable state where needed, and lightweight local use without mandatory infrastructure. The core must not delegate orchestration to LangChain, CrewAI, AutoGen, or LangGraph.

## Intended capabilities

- Provider-neutral model gateway with capability negotiation, streaming, normalized errors, and accounting.
- Async agent runtime, typed tool registry, policy checks, sessions, events, checkpoints, and cancellation.
- Versioned skills with manifests, validation, permission declarations, discovery, and controlled execution.
- Optional PostgreSQL durability through a TypeScript Prisma persistence service; optional pgvector and Redis.
- Workflow and bounded multi-agent orchestration, human approval, integrations, evaluation, and observability.
- SDK and CLI first; optional independent visual inspector later.

For local gateway checks, see the [YANTRA-002 smoke-test guide](docs/development/smoke-testing.md). The smoke CLI is not an agent runner.

Skills, PostgreSQL persistence, web/browser, workflows, and distributed capabilities remain design targets. The model gateway supports opt-in deterministic routing; adaptive routing remains experimental. See the [feature matrix](docs/project/feature-matrix.md) and [roadmap](ROADMAP.md).

## Architecture at a glance

```mermaid
flowchart LR
    App[Application / public SDK] --> Runtime[Python async runtime]
    Runtime --> Gateway[Provider-neutral model gateway]
    Gateway --> Providers[Provider adapters / local inference]
    Runtime --> Policy[Policy and approval checks]
    Policy --> Tools[Tool and skill execution]
    Tools --> Sandbox[Optional isolated workers]
    Runtime --> Events[Typed events / telemetry]
    Runtime --> Adapter[Python persistence adapter]
    Adapter -->|versioned RPC; proposed HTTP initially| Service[TypeScript persistence service]
    Service --> Prisma[Prisma Client / Migrate]
    Prisma --> PG[(PostgreSQL)]
    PG -. optional extension .-> Vector[pgvector]
    Inspector[Optional Next.js inspector] -. future read APIs .-> Service
```

The Python runtime never imports Prisma or accesses its generated client. Transient loop state stays in process unless a durability requirement makes persistence necessary. Cross-service calls are reserved for durable operations, not every model/tool transition. See [system design](docs/architecture/system-design.md) and [persistence architecture](docs/architecture/persistence-architecture.md).

## Execution model

The proposed kernel creates a run within a session, assembles bounded context, sends a capability-aware request to a provider adapter, validates the response, and authorizes each proposed tool call independently of model output. Tool results become typed observations and events. A run ends in a terminal state or suspends at an approval, budget, or recovery boundary. Durable checkpoints support recovery but do not promise exactly-once external effects.

```mermaid
sequenceDiagram
    participant A as Application
    participant R as Runtime
    participant M as Model adapter
    participant P as Policy
    participant T as Tool executor
    A->>R: start(agent, input, budgets)
    R->>M: request(context, capabilities)
    M-->>R: assistant response / proposed calls
    R->>P: authorize(call, principal, policy)
    P-->>R: allow / deny / approval required
    R->>T: execute(validated call)
    T-->>R: bounded result
    R-->>A: event stream and result
```

## Proposed technology

| Area | Proposed choice |
|---|---|
| Implemented core | Python 3.12+, asyncio, Pydantic v2, typed `Protocol` interfaces |
| Python tooling | uv, hatchling, Ruff, Pyright, pytest, pytest-asyncio, Hypothesis |
| Durable persistence | PostgreSQL, TypeScript service, Prisma ORM and Prisma Migrate |
| Local persistence | In-memory adapter; no database required for simple local execution |
| Optional infrastructure | pgvector for selected retrieval use cases; Redis only when coordination/cache needs justify it |
| Web capabilities | HTTPX, Beautiful Soup, Playwright |
| Observability | OpenTelemetry, structlog, structured JSON logs; optional Prometheus/Grafana |
| Developer tools | Standard-library argparse smoke runner, MkDocs Material, Mermaid |
| Infrastructure | Docker, GitHub Actions, PostgreSQL; optional Redis/container workers |
| Future inspector | Next.js, TypeScript, Tailwind CSS; never required by SDK |

Dependencies are defined in `pyproject.toml`; HTTPX supports the model gateway and keyring is an optional credentials extra. YANTRA is licensed under Apache-2.0.

## Model and capability architecture

Adapters normalize transport, authentication, streaming chunks, usage, and provider errors into versioned YANTRA contracts. The current gateway implements OpenAI, Anthropic, Gemini, DeepSeek, Ollama, OpenRouter, OpenCode Zen/Go, and a configurable OpenAI Chat Completions-compatible subset. Capabilities are negotiated per model/deployment; unknown support stays unknown. Mocked HTTP tests do not establish live provider compatibility. See the [provider verification matrix](docs/features/provider-verification.md), [model gateway](docs/architecture/model-gateway.md), and [provider contract](docs/specifications/model-provider-contract.md).

## Tools and skills

Tools are individual executable capabilities with schemas, permissions, side-effect classification, limits, and audit events. Skills are immutable-version packages of instructions, resources, metadata, dependencies, and declared capabilities; they are not trusted executable code. The model can suggest a tool call but cannot authorize itself. Imported or generated skills remain untrusted pending validation and approval. See the [tool contract](docs/specifications/tool-contract.md) and [skill ecosystem](docs/architecture/skill-engine.md).

## Persistence and security

The proposed TypeScript service owns database access and Prisma migrations. The Python adapter speaks a versioned RPC contract; initial transport recommendation is HTTP/JSON over authenticated TLS because it is inspectable and operationally straightforward. gRPC and in-process alternatives are evaluated in the [persistence service design](docs/database/persistence-service.md). No raw credentials belong in database tables. Tool, browser, plugin, and sandbox boundaries require least privilege; Docker alone is not considered a complete security boundary. See [threat model](docs/security/threat-model.md).

## Install and run the offline agent

The `0.2.0` candidate is not published to PyPI. To try the current source, clone
the repository and install its locked development environment:

```bash
git clone https://github.com/Rishit1769/Yantra.git
cd Yantra
uv sync --locked --all-groups
uv run yantra --version
uv run yantra doctor
uv run yantra quickstart
```

The quickstart uses only a deterministic mock provider and a local calculator;
it makes no network requests. Its final response is:

```text
Final answer: 12 + 8 = 20. The sum is 20.
```

It demonstrates a complete model → tool → model cycle using the public
`ModelGateway`, `AgentExecutionEngine`, and `ToolRegistry` APIs. The
`yantra-smoke` gateway diagnostic CLI remains available. See the
[installation guide](docs/getting-started/installation.md), [CLI reference](docs/features/cli.md),
[agent quickstart](docs/guides/agent-quickstart.md), and [developer-preview policy](docs/development/developer-preview-policy.md).

## Core contracts quickstart

Install the checkout and development tools with `uv sync --all-groups`. This example exercises the mock provider only; it does not run an agent loop or make network requests.

```python
import asyncio

from yantra.core.messages import Message, MessageRole, TextContent
from yantra.providers import ModelRequest, MockProvider

request = ModelRequest(
    model_id="mock-small",
    messages=(Message(role=MessageRole.USER, content=(TextContent(text="Hello"),)),),
)
provider = MockProvider([MockProvider.text_response(request, "Hello from YANTRA")])
response = asyncio.run(provider.complete(request))
print(response.message.content[0].text)
```

See [development setup](docs/development/setup.md) and the [core API reference](docs/specifications/core-runtime-api.md). Tool registry examples and API limitations are described there.

## Repository and documentation

Python source is under `src/yantra`; unit tests are under `tests`; packaging/tooling are in `pyproject.toml`; cross-platform CI is in `.github/workflows/ci.yml`. Use [documentation index](docs/index.md) to navigate; begin with [core API reference](docs/specifications/core-runtime-api.md), [runtime kernel](docs/architecture/runtime-kernel.md), [security](docs/security/threat-model.md), and [acceptance criteria](docs/roadmap/acceptance-criteria.md).

## Roadmap and contribution

Milestones proceed from packaging/contracts/runtime to durability, skills and secure tools, orchestration, and developer platform. Each milestone has gates; checklist completion alone does not establish production readiness. See [ROADMAP.md](ROADMAP.md), [contributing](CONTRIBUTING.md), [governance](GOVERNANCE.md), and [security reporting](SECURITY.md). NIRMAAN is a separate downstream application and must consume a versioned public YANTRA SDK; see [integration boundary](docs/integrations/nirmaan.md).

## License

Copyright 2026 Rishit Singh.

YANTRA is licensed under the Apache License, Version 2.0.

See the [LICENSE](LICENSE) file for the complete license terms.
