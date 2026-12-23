FORCE-Task: T-F09-effect-contract
FORCE-Domain: effect-recovery

## Goal
Define effect-journal transaction data contracts in /Users/rishitsingh/Coding /Yantra. Read Git status, approved §12.5 and §13.4, and current execution claim models.

## Decisions already made
Use immutable owner/run/task/account and policy bindings, stable logical effect ID and unique attempt/claim identities. Model authorize, redeem and settle request/receipt shapes for the A/B/C transactions. Claim fields bind exact digest, expiry and lease fence. Evidence distinguishes accepted, confirmed, pre-dispatch failure and uncertain outcomes. Keep transitions fail closed and bounded; omit raw argument and credential payloads. Do not implement a database or mint real claims in this unit. Existing runtime tool claims remain separate process-local API until durable integration.

## Code map
src/yantra/tools/execution.py, src/yantra/tools/policy.py, src/yantra/core/serialization.py and identity.py. SQLite, Prisma and standalone state transaction workers own disjoint files.

## Scope
Only src/yantra/storage/effect_contract.py, tests/unit/test_v1_effect_contract.py and docs/architecture/effect-journal-contract.md. No actual effects, storage implementation, runtime integration, deployment or secrets. Preserve approved spec. Do not commit or push.

## Red first
Exercise invalid enum and owner/version bindings, replayable receipt evidence, mismatched invocation/claim/fence, missing uncertainty reason, stable digest/canonical limits, and distinct transaction inputs. Assertions should reflect accepted versus confirmed and unknown needs reconciliation.

## Checks
Focused pytest, Ruff and strict source Pyright using uv.

## Parity
Fixture-only data contracts. Follow-on transactions prove atomicity and crash evidence.

## Reply
List files, checks and open integration. Use only synthetic IDs.
