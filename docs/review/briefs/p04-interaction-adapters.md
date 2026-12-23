FORCE-Task: T-F06
FORCE-Domain: controlled-interaction

## Goal
Wire optional controller-backed observation adapters to trusted runtime registrations in /Users/rishitsingh/Coding /Yantra, under approved §9.4–9.7. Read Git status, interaction.py, engine and registered workspace/HTTPS tool patterns first.

## Decisions already made
Provide explicit, owner-scoped in-process registration for read-only browser page and desktop window observations from a trusted host-supplied backend. Require live exact target evidence, active compatible backend, verified controls and in-scope request immediately before calling it; reject changed targets and missing backend. Return strictly bounded typed text with actual target checking, no credential/header/user profile data or raw OS diagnostics. Backend API should report its actual observed target/state, checked before results are accepted. Immutable owner scopes cannot be selected by model arguments. No useful runtime action where an actual platform backend is missing. Consequential actions remain disabled until durable dispatch. Use existing fixture mock patterns and established host-capability limits where relevant.

## Code map
src/yantra/tools/interaction.py provides current controller evidence, trusted host and InteractionAdmission; workspace_tools.py and http_read_tool.py show ordinary owner-bound tool definitions. Required limits and browser egress controls are already documented. Per-adapter lifecycle and actual host control evidence still require appropriate backend before advertising capabilities.

## Scope
Only src/yantra/tools/interaction_tools.py, tests/unit/test_v1_interaction_tools.py and docs/security/controlled-interaction.md. No Playwright dependency, live browser or desktop interaction, access to any real app, subprocess, external writes or changes to existing policy/engine. Preserve approved spec. No commit, push or deploy.

## Red first
Normal engine gets a bounded observation through correct controller and owner, while absent capability, changed state, foreign owner, missing scope, invalid backend result and oversized content deny before exposing data. No consequential action registered.

## Checks
Focused pytest, Ruff and strict Pyright with uv.

## Parity
Fixture-backed only. Document requirement for actual platform backends and independent verification.

## Reply
Summarize files, exact test evidence and integration limits.
