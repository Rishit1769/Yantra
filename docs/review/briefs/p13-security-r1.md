FORCE-Task: T-R-SECURITY
FORCE-Domain: security-hardening

# Goal
Repository: /Users/rishitsingh/Coding /Yantra (path has a space). Build a cross-cutting security negative suite, `tests/security/`, that exercises the already-implemented controls end to end. Spec: dream_build.md chapter 27 (lines 4404-4580: 27.1 threat model, 27.2 authorization decision points, 27.3 secrets, 27.4 failure handling, 27.5 hardening register), plus the draft-only rule in §8.5. Read those lines first. Do not edit dream_build.md.

# Required coverage
Each test must use real repository modules, with fakes only at external network/provider edges:
- Malformed input at service IPC, relay ingress, MCP JSON-RPC, inspector HTTP and config.
- Replay of a one-time approval and of a dispatch claim.
- Stale approval/digest/epoch.
- Cross-owner access (runtime service, accounts, memory, inspector, distributed).
- Uncertain effects are never auto-retried.
- Malicious skill import (executable content, path traversal).
- Egress denial for the HTTP read tool (private IPs and redirect to private).
- Vault redaction (seed fake secrets; assert they are absent from logs, telemetry exports, events, CLI output and evaluation exports).
- Untrusted email/browser content injection stays labelled untrusted and cannot grant tools.
- A cancellation race.
- AC-R-NO-EMAIL-DELIVERY end to end: with skills, schedules, MCP connectors and controlled interaction combined, no path can send email (registry deny, Gmail/Outlook send endpoints refused, MCP tool named send refused, scheduled workflow cannot send).
- Provider unavailable does not reroute without policy.

Add `docs/security/threat-model-verification.md`. It maps each 27.1/27.5 threat to the test file(s), and lists residual risks verbatim as limitations (not as solved).

# Rules
- Discover APIs by reading the existing modules and their tests (tests/unit/test_v1_*). Prefer composing existing helpers.
- If a test reveals a real gap, do NOT weaken the test. Make the smallest fix in the source module and list it explicitly under "SOURCE FIXES" in your reply. Fixes must be tiny and in-scope; if a fix is larger than about 40 lines, leave the test xfail(strict=True) with a reason and report it.

# Scope
tests/security/** (add an empty __init__.py if needed by the layout; check how tests/unit is collected), docs/security/threat-model-verification.md, plus minimal source fixes as above.

# Checks
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q tests/security && uv run pytest -q

# Reply
Files, test counts, SOURCE FIXES, xfails, LANE NOTES. Do not commit.
