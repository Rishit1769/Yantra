FORCE-Task: T-F06-controlled-interaction
FORCE-Domain: controlled-interaction

## Goal
Add the fail-closed admission and exact target revalidation component for optional browser/desktop operation in /Users/rishitsingh/Coding /Yantra. Use approved §9.4–9.7 and §8.5. Check Git and code status before editing.

## Decisions already made
Reuse typed owner identity and exact grant/effect concepts. Trusted operator/controller identifies app/window or isolated browser context and reports bounded actual state and permission evidence. Only supported observation operations can proceed under exact scope. Model coordinates, user-facing target strings and backend availability alone confer no authority. A preview for a consequential action binds canonical target/state, action, authority epoch and expiry; changed target/state or explicit delivery semantics fail closed. No consequential action dispatch until the P05 journal. Absent verified browser egress including subresources or missing OS permissions deny. Keep browser and desktop capability distinct.

## Code map
src/yantra/core/identity.py, src/yantra/tools/policy.py, isolation.py and draft_policy.py. Use existing canonical typed tools and do not edit them. Separate new controlled interaction contract.

## Scope
Only src/yantra/tools/interaction.py, tests/unit/test_v1_interaction.py, docs/security/controlled-interaction.md. Add no desktop driver, Playwright launcher, shell, actual computer input, live network, dependencies or platform claims. This is one admission component, followed by later adapter work. Preserve approved spec. Do not commit, push or deploy.

## Red first
Tests for absent/unsupported backend, cross-owner/context and stale-state denials, missing permissions/egress controls, model target strings not granting authority, consequential effect requiring exact approval evidence and prohibited mail delivery.

## Checks
Focused pytest, Ruff and strict source Pyright with uv.

## Parity
Use fixtures only. Document contract versus actual host capability.

## Reply
Summarize files, red/green tests and integration limits.
