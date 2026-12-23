FORCE-Task: T-F04-runtime-supplement-composition
FORCE-Domain: context-compiler

# Goal
Wire the verified optional host supplement assembly seam to the local runtime's normal bounded provider-request path. Repository /Users/rishitsingh/Coding /Yantra. Inspect current Git and relevant files first. Approved §§7.1–7.5, lines 1678–1753, especially host-supplied lower-trust selected material.

# Decisions already made
2b3ea50 adds validated immutable HostSupplement and separate assemble_host_request_context; a425fb3 preserves mandatory schemas and ranks optional schemas. Install an explicit trusted host composition port for bounded already-authorized supplement inputs per model turn; no user-configured injection, no auto-discovery or automatic durable memory retrieval. Give the host port only minimal authenticated purpose/scope and selected step facts, enforce bounds and typed fail-closed errors before provider call and preserve NoConfig startup. Actual skill/memory adapters and default admission remain separate.

# Code map
src/yantra/runtime/engine.py _generate_request/_assemble_context, current RuntimeContextSettings, Principal, src/yantra/context/assembly.py, existing host composition patterns in runtime/host.py. Keep the seam small without modifying tool dispatch authorization.

# Scope
Minimal runtime composition code, focused runtime/context tests and docs/architecture/context-compiler.md. Don't change other domains, approved spec, storage or skill registry, credentials, remote state or staging.

# Red first
Exercise real local provider argument composition with safe untrusted role and digest, foreign/credential data refused before provider call, mandatory protocol preserved, no behavior change with no port, and no supplement lookup when context assembly disabled.

# Checks
Run focused runtime and context tests, Ruff lint and format and Pyright. Report exact counts.

# Parity
Standalone compile API unchanged. No model/provider schema changes and no new public SDK request element.

# Reply
Changed files, tests, limitations and concise LANE NOTES. Do not commit or stage.
