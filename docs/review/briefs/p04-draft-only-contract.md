FORCE-Task: T-R-NO-EMAIL-DELIVERY-contract
FORCE-Domain: draft-only-authorization

## Goal
Define the non-overridable product boundary for mail delivery in /Users/rishitsingh/Coding /Yantra. Use dream_build.md §1.6, §8.5, §18.1–18.3 and §19.2. Check Git and the existing authorization types first.

## Decisions already made
Use a closed operation classification supplied by trusted adapters, never by a model or arbitrary name string. Admit enumerated read and draft operations with an exact account context. Deny explicit delivery, alternate delivery, generic/unclassified mailbox mutations and ambiguous external writes with no approval override. Calendar invitations have their separate effect and do not flow through mail. Model-proposed tool names are not evidence of semantics. A routine grant permits only explicit draft operation(s) under pinned account, purpose, recipient and attachment limits, expiry, current policy/grant epoch and maximum count. A grant record by itself cannot dispatch, and durable debit/claim integration remains P05/P08.

## Code map
src/yantra/tools/policy.py supplies typed exact grants and strict engine wrapper is separate. Place independent draft-only models/decision helper in src/yantra/tools/draft_policy.py. Connectors later consume this common contract. There are no current Gmail or Graph mail mutation adapters to wire.

## Scope
src/yantra/tools/draft_policy.py, tests/unit/test_v1_draft_policy.py, docs/security/draft-only-mail.md only. Data and pure policy checks only. No sending implementation, live mail access, credential use, connector transport, broad capability extension or runtime changes. Preserve approved spec. Do not commit, push or deploy.

## Red first
Use synthetic fixture accounts and demonstrate that assumed approval cannot convey authority for denied operations, and routine grant request changes in account, recipient, attachment, purpose, operation, expiry, version or count are denied. Keep benign draft paths and independent calendar semantics explicit.

## Checks
Focused tests, Ruff, strict source Pyright with uv interpreter.

## Parity
Pure offline policy. Later adapters still need transport/path capability mediation and atomic durable debit. Claim current coverage only.

## Reply
Summarize files, results and any open integration; no real account data.
