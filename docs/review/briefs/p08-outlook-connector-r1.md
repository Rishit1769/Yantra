FORCE-Task: T-R-OUTLOOK-connector
FORCE-Domain: mail-connectors

# Goal
In /Users/rishitsingh/Coding /Yantra implement the Outlook (Microsoft Graph v1.0) mail connector for bounded read/search and draft persistence only, plus the shared normalized draft contract from §18.2 that the Gmail connector will reuse. Spec dream_build.md §18.2 models (lines 3360-3390), §19.1–19.3 (lines 3419-3505), and approved hard rule: no email delivery ever. Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- New package src/yantra/integrations/mail/ (__init__.py, drafts.py, outlook.py).
- drafts.py: exactly `MailDraftInput{account_id, kind: NEW|REPLY|FORWARD, to, cc, bcc, subject, text?, html?, source_message_id?, draft_id?, expected_version?, attachment_refs, disclosure_policy}`, `MailDraftResult{effect_id?, attempt_id?, state, provider_draft_id?, thread_id?, view_url?, content_ref?, receipt?}`, `DraftState = LOCAL_ONLY|SAVED|UPDATED|CONFLICT|UNSUPPORTED|DENIED|FAILED|UNKNOWN` (no SENT/DELIVERED). Validation: addresses via a strict bounded parser, reject CR/LF anywhere in subject/addresses (header injection), <=100 recipients, subject <=998, body bytes bounded; REPLY/FORWARD require source_message_id; no reply-all inference.
- outlook.py: `OutlookMailConnector(binding: AccountBinding, token_provider (TokenRefresher.get_access_token), http: httpx.AsyncClient, quota: ConnectorQuota)`. Base URL fixed `https://graph.microsoft.com/v1.0`. Operations: `search(query, folder?, page_size<=50, cursor?)` GET /me/messages (or /me/mailFolders/{id}/messages) with $top/$select minimal fields, `@odata.nextLink` accepted only if same origin+path prefix (validate; else error) and returned as opaque account-bound cursor (HMAC or binding-id prefix); `get_message(id)`; `create_draft(input)` NEW => POST /me/messages, REPLY => POST /me/messages/{id}/createReply then PATCH recipients/body, FORWARD => createForward then PATCH; validate response `isDraft is True` and id present, else state FAILED/UNKNOWN; `update_draft(input)` requires draft_id: GET to confirm isDraft and compare changeKey with expected_version, PATCH with If-Match when available, mismatch => CONFLICT (never overwrite). Resource IDs validated (bounded charset) before URL interpolation (quote).
- Hard deny list: any method that would call /send, /sendMail, /reply, /replyAll, /forward (non-create), /move, /copy, DELETE — implement an internal `_request` guard that refuses paths matching delivery/mutation patterns before dispatch (test it directly). Scope check: binding.granted_scopes must not contain Mail.Send (raise) and drafts require Mail.ReadWrite.
- Effects: provide `OutlookDraftExecutor` implementing `SealedEffectExecutor` (src/yantra/runtime/durable_effects.py) so draft creation runs through `DurableEffectCoordinator` (journal A/B/C). Ambiguous outcome (timeout/transport error after send) => UNKNOWN; `reconcile(input, created_after)` lists recent drafts (GET /me/mailFolders/drafts/messages filtered by createdDateTime and exact recipients+subject+body digest; a matching subject alone is NOT proof) and returns SAVED with id only on exact match, else UNKNOWN requiring user review. Never auto-create a second draft.
- Graph unavailable => return LOCAL_ONLY with content_ref and no persistence claim. HTML from messages is treated as untrusted: return text with HTML stripped via a conservative stdlib html.parser-based extractor (no remote images, no links followed).
- Quota: every request acquires `ConnectorQuota` permit (account_key, operation); 429 / Retry-After recorded on the permit.

# Scope
May create/edit only: src/yantra/integrations/mail/{__init__,drafts,outlook}.py, tests/unit/test_v1_mail_drafts.py, tests/unit/test_v1_outlook_connector.py, docs/features/outlook-mail.md (new; Implemented vs requires live verification). Off-limits: src/yantra/integrations/accounts/* and mcp/* (read only), src/yantra/tools/*, src/yantra/runtime/* (read only), dream_build.md. Do not stage or commit.

# Red first
httpx.MockTransport tests: search pagination with foreign nextLink rejected; new/reply/forward draft creation validates isDraft; edit with stale changeKey => CONFLICT and no PATCH; attempts to call send/sendMail/reply/forward/move/DELETE paths refused before any HTTP request (transport sees zero calls); binding with Mail.Send refused; ambiguous create => UNKNOWN and reconcile requires exact digest match; Graph 503 => LOCAL_ONLY; 429 Retry-After blocks via quota; CR/LF in subject rejected; DurableEffectCoordinator happy path with a fake journal (reuse fakes from existing tests/unit/test_v1_durable_effects*.py if present).

# Checks
uv run pytest -q tests/unit/test_v1_mail_drafts.py tests/unit/test_v1_outlook_connector.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
