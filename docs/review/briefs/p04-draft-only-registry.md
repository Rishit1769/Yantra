FORCE-Task: T-R-NO-EMAIL-DELIVERY
FORCE-Domain: draft-only-authorization

## Goal
Enforce the draft-only semantic boundary at trusted registry registration in /Users/rishitsingh/Coding /Yantra. Use approved §1.6, §8.5 and §27.5. Check Git and current code first.

## Decisions already made
Reuse MailAdapterRegistration and closed operation classes in draft_policy.py. Provide one explicit adapter registration entry that accepts only operation-classified definitions, checks exact account where required, refuses prohibited and unclassified operations before mutation, and never advertises them. Unknown external write semantics deny; draft write registrations must remain unavailable to engine execution until journal mediation exists. Do not infer authority from names. Existing ordinary trusted local callable registry API is compatible; documented trusted-code residual remains. There are no live connector adapters in current phase. Later skills, schedules, MCP and connector integration must exercise the same invariant.

## Code map
src/yantra/tools/registry.py, base.py and draft_policy.py. Use implemented ToolDefinition metadata where needed. The separate worker only edits subprocess/execution/executor, which are off scope here.

## Scope
src/yantra/tools/registry.py, src/yantra/tools/base.py and src/yantra/tools/draft_policy.py as needed, tests/unit/test_v1_draft_registry.py and docs/security/draft-only-mail.md. No live connector, auth, sending, external write, transport or runtime code. Preserve approved spec. Do not commit, push or deploy.

## Red first
Verify an adapter-declared forbidden operation under an innocuous name and unclassified/missing declarations are rejected before registry mutation or schema advertising. Explicitly declared read can register. Draft write cannot dispatch under current process-local path.

## Checks
Focused pytest, Ruff and strict Pyright using uv.

## Parity
Fixtures only. Report local boundary and later cross-system verification.

## Reply
Summarize files, exact tests and remaining integration risks.
