Domain: draft-only-authorization
Approved spec: 7166dd3e059e538f6a0e59351564890f0d827d3500068fbce38cbe5db3431f99
dream_build.md:755–762 · Enforce draft-only email throughout the product
Initial scope: src/yantra/tools/draft_policy.py, tests/unit/test_v1_draft_policy.py, docs/security/draft-only-mail.md
Use the approved task's acceptance checks and verify current state before implementation.

Draft-only policy lives in src/yantra/tools/draft_policy.py. Trusted adapters classify exact operations; hard denials have no approval override. Routine draft eligibility checks account, purpose, recipient and attachment constraints, expiry, epoch and count. This is policy only. Later adapters must authenticate and validate actual provider paths and debit grants atomically before dispatch.


Mail adapter admission requires explicit closed operation classification and a shared owner. Only scoped read definitions are executable. Draft writes are quarantined. Product-wide verification depends on actual connector and workflow paths.
