## Goal
Exercise the P02 keyed lazy-resource lifecycle through the existing provider registry/gateway and a normal engine run. Follow approved §2.4–2.6 (861–952).
## Decisions already made
Create a lazy provider adapter in src/yantra/providers/lazy.py using the existing ResourcePool. It exposes configured provider_id and declared capabilities without activation, and delegates complete and supported streams after acquiring its configured ResourceKey and a trusted host admission context. Hold the resource lease for the duration of the request/stream and ensure cancellation releases it. Validate that the factory-produced provider identity matches the configured ID before accepting it; close invalid output without leaking or exposing details. The host owns and explicitly closes the adapter. Reuse ResourcePool idle eviction and shutdown reporting. Existing eager adapters and registry contract keep their current behavior. The key contains bounded account reference, trust domain, transport and config version, with no raw credentials. No network in tests; the caller supplies owned async factory, closer and admission context.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. src/yantra/runtime/resources.py ResourcePool/ResourceKey/ShutdownReport. Existing provider contracts in src/yantra/providers/base.py. The normal registry contract lives in providers/registry.py and normal routing in providers/gateway.py. Reuse typed provider errors. No edits needed to the registry/gateway.
## Scope
Only src/yantra/providers/lazy.py, tests/unit/test_v1_lazy_provider.py, docs/architecture/lazy-resource-lifecycle.md. Preserve approved spec and sibling engine work. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Gateway or engine fixture registers a lazy provider; inspect capabilities before activation, concurrently generate through it and assert exactly one real adapter creation and one startup reservation. Test that stream cancellation releases its lease, unused provider stays uninitialized, identity mismatch closes, and host shutdown closes the owned adapter.
## Checks
Run bounded pytest for the new test file plus existing gateway and lifecycle tests. Ruff check/format and strict Pyright with explicit uv interpreter.
## Parity
Deterministic scripted provider and admission mocks. No network or credentials.
## Reply
At most eight lines with files, red/green checks and any integration gaps.
