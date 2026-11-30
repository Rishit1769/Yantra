# Model Gateway

The gateway presents a stable request/response/stream contract while adapters translate provider-specific protocols. It must negotiate capabilities for the selected model/deployment and preserve provider identity and request IDs.

```mermaid
flowchart LR
  Runtime --> Gateway[Capability-aware gateway]
  Gateway --> Router[Optional policy router]
  Router --> OpenAI[OpenAI adapter]
  Router --> Anthropic[Anthropic adapter]
  Router --> Google[Google adapter]
  Router --> Local[Ollama / compatible endpoint]
  Gateway --> Normalize[Normalized stream, errors, usage]
  Normalize --> Runtime
```

Adapter responsibilities: auth reference resolution, timeout/cancellation, streaming chunk normalization, capability declaration, schema validation, provider error classification, usage passthrough, and rate-limit metadata. Tool authorization remains in runtime. Capability discovery may be static, provider queried, or operator-configured; provenance and freshness are recorded. Tool calling, JSON/structured outputs, streaming, vision, and usage details vary. Unsupported requested capabilities produce a typed unsupported-capability error or an explicit caller-approved fallback. Silent downgrade is prohibited.

YANTRA-002 provides a Python `ModelGateway`, explicit provider registry, bounded model catalog, provider adapters (OpenAI, Anthropic, Gemini, DeepSeek, Ollama, OpenRouter, OpenCode Zen/Go, and a configurable OpenAI Chat Completions-compatible subset), and normalized streaming events. RR-004's provider tests use mocked transports; narrow user-reported OpenCode Go evidence and capability limitations are recorded in the [provider verification matrix](../features/provider-verification.md). The configured hosted CI matrix passed on Ubuntu/macOS/Windows and Python 3.12–3.14 in RR-003. Live provider/model/account compatibility remains distinct and mostly unknown; mocked tests and CI do not establish it.

Retries apply only when failure classification and request semantics permit. A request that may have been accepted by the provider is ambiguous; duplicate inference can incur cost and differs from side-effect duplication. `ProviderTimeoutError` is ambiguous by default and is not retried unless `RetryPolicy(retry_accepted=True)` explicitly accepts that duplicate-charge risk. Bounded HTTPX transport classifies connect, connect-timeout and pool failures as pre-acceptance (`accepted=False`); read/write timeouts, protocol interruptions and other non-connect network failures are recorded as ambiguous (`accepted=True`), and the outer `asyncio` request deadline stays ambiguous. A 5xx response can come from a proxy or server after inference starts, so it carries possible acceptance. HTTP 425 records pre-acceptance refusal. Malformed or non-finite `Retry-After` values yield no server-directed wait. Retries and fallbacks share one monotonic deadline derived from `ModelRequest.timeout_seconds`: each attempt is bounded by the remaining budget, a retry delay that cannot fit is not taken, and fallback is skipped once the deadline is exhausted. A provider `Retry-After` is a minimum wait and is never shortened to the local backoff cap; a Retry-After that exceeds the remaining deadline ends the request with the provider error. Each real attempt records a fresh invocation ID in gateway events while `request_id` remains the stable correlation key. Fallback is explicit, records route decision, and must preserve required capabilities and data residency constraints. Normalized transport errors suppress upstream exception chains to keep request and response secrets out of tracebacks. API keys are never logged or persisted. Cost is an estimate from versioned pricing metadata and reported usage, never a fabricated fact. See [provider contract](../specifications/model-provider-contract.md) and [routing](../features/model-routing.md).

`ModelGateway` accepts a host-owned `ProviderAttemptGate`, `ProviderAttemptBudget`
and per-provider `ProviderEndpointKey` mapping. One host can share those objects
across runs. When admission is configured, the gateway checks the matching key
before each attempt, including retry and fallback. It acquires a permit within
the request deadline and reserves the configured input plus maximum output token
estimate and the catalog maximum USD cost where those estimates are available.
Strict ledgers reject missing estimates for constrained dimensions before dispatch.
Completed attempts release their permit before any retry wait or fallback.
A server-directed pause constrains new attempts under the same endpoint and
account key. Quota errors use the configured cooldown.

Completion settles reported token usage and cost. Unknown dimensions retain
their reservation as conservative exposure. A proven pre-transmission failure
releases that estimate. Once submission may have occurred, a deadline,
malformed reply or cancelled caller preserves the exposure. A validated
terminal streaming event settles its attempt before reaching the consumer.
An interrupted stream keeps any usage already reported, including when the
consumer closes the iterator. Provider pulls use the remaining monotonic
deadline, leaving caller code between events free to run.

An explicitly enabled billable credential smoke test makes one admission-checked
attempt. With host admission configured, it uses the credential reference of
the registered account. An override reference needs its own registered account
before a billable check.
