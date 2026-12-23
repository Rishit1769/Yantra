## Goal
Complete the offline provider transport conformance matrix for F02 in /Users/rishitsingh/Coding /Yantra. Read dream_build.md §5.1–5.6 and docs/features/provider-verification.md.
## Decisions already made
Prior tests cover provider-specific positive formatting and some errors. Add compact parameterized mocked coverage through each built-in adapter for common auth, bad response, timeout and rate-limit classification where those error categories apply. Test distinct OpenCode Zen and Go configurations via their documented, already implemented mappings. Preserve unknown live entitlement and capability claims.
## Code map
Read tests/unit/test_provider_adapters.py and use its fixtures and request patterns as examples. src/yantra/providers/adapters holds built-ins, http.py handles the shared transport, and MockProvider is deterministic offline. Another worker changes catalog.py and registry.py, and a separate worker changes gateway.py. Avoid reliance on uncertain new interfaces.
## Scope
Own only tests/unit/test_v1_provider_conformance.py and docs/features/provider-verification.md. Use synthetic values and MockTransport exclusively. Exercise only capabilities backed by adapter metadata and the selected fixture. If a genuine production defect is found, report the safe reproduction to the orchestrator and leave implementation files unchanged. Preserve the approved spec. No commit, push, deploy or live credentials.
## Red first
Prove provider-specific adapters emit normalized failure categories without leaking body canaries. Exercise 401, 429 with larger Retry-After, invalid JSON and connect or read timeout against each relevant network adapter. Add positive supported stream/tool fixtures only where current matrix has a real gap.
## Checks
Run focused new and original adapter tests, Ruff lint and format, and independent offline execution with no credential-dependent flags.
## Parity
Mocked transport only. Preserve existing user-reported live evidence and clearly distinguish it from results of this task.
## Reply
Report files, exact test counts, gaps by adapter and safe reproduction of any blockers. Omit credential values and raw response payloads.
