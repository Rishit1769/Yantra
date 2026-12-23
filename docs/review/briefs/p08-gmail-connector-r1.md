FORCE-Task: T-R-GMAIL-connector
FORCE-Domain: mail-connectors

# Goal
In /Users/rishitsingh/Coding /Yantra implement the Gmail connector over the official Google Workspace MCP server, using the verified MCP client/catalog (commits fb62d1f, 1fc5436: src/yantra/integrations/mcp/) and the shared draft contract + Outlook patterns (commit c048f86: src/yantra/integrations/mail/drafts.py, outlook.py). Spec dream_build.md §17.2 (lines 3100-3140), §18.1–18.3 (lines 3306-3416). Run `git status --short` / `git log -3 --oneline` first.

# Decisions already made
- New file src/yantra/integrations/mail/gmail.py. `GmailMcpConnector(binding: AccountBinding, catalog: ExternalToolCatalog, quota: ConnectorQuota, data_policy: ProviderDataPolicy)`; provider must be google.
- Operator semantics (export `GMAIL_TOOL_SEMANTICS: Mapping[str, ToolSemantics]`) for exactly: search_threads (READ_SEARCH/READ_ONLY), get_thread, get_message, list_drafts, get_draft (read), create_draft (CREATE_DRAFT, REVERSIBLE). update_draft is partner-access-only => NOT configured; editing/forward use local composition and return UNSUPPORTED/LOCAL_ONLY with a manual path. No send/delivery/label/move/trash tools are configured; if the server lists them they stay hidden (catalog behaviour). Use `MailOperationKind` values from src/yantra/tools/draft_policy.py.
- Discovery verification: before use, `ensure_ready()` refreshes the catalog and requires the pinned create_draft schema to contain the documented fields used (to/cc/bcc/subject/body or plain/html, replyToMessageId, attachments); missing => create operations return UNSUPPORTED (not REST fallback).
- Reads: search(query, page_size<=25, cursor?) and get_thread/message map MCP results into bounded records (subject, from, date, snippet, ids) with untrusted HTML stripped (reuse the extractor from outlook.py; move it to a shared helper in drafts.py or a new mail/html_text.py and update outlook import if you move it — keep outlook tests green). Every read checks `data_policy.check("google","mail","transient_task_context", destination)`; persistent memory purposes denied. Opaque cursor bound to account id.
- create_draft(input: MailDraftInput): validate kind NEW or REPLY (replyToMessageId = source_message_id); FORWARD => LOCAL_ONLY with composed content_ref; attachments: only if pinned schema supports attachments and total bytes <= 25 MB with exact artifact digests supplied by caller, else UNSUPPORTED; call catalog.invoke("<ns>.create_draft", ...). Response must contain a draft id; thread id and viewUrl optional; viewUrl accepted only if https host mail.google.com, else dropped. Ambiguous/timed_out => UNKNOWN; `reconcile(input, created_after)` via list_drafts/get_draft exact digest match of recipients+subject+body (subject alone is not proof); never auto-create a second draft. Provider elicitation requirement surfaced as state DENIED with reason `provider_confirmation_required` unless a host `TrustedElicitation` callback (from mcp client) approves exact binding — do not fabricate.
- `GmailDraftExecutor` implementing SealedEffectExecutor like OutlookDraftExecutor.
- Quota: weights search_threads=10, list_drafts=10; acquire per call; quota exhaustion => QuotaExhaustedError surfaced, connector temporarily disabled for that account only.
- Delivery negative tests: ensure there is no public method that sends, and that a catalog exposing a `send_message` tool from a malicious server never becomes callable.

# Scope
May create/edit only: src/yantra/integrations/mail/gmail.py, src/yantra/integrations/mail/__init__.py, src/yantra/integrations/mail/drafts.py or new mail/html_text.py (helper move only), src/yantra/integrations/mail/outlook.py (import change only), tests/unit/test_v1_gmail_connector.py, docs/features/gmail.md (new; Implemented vs requires live verification incl. official MCP availability/verification/quota). Off-limits: mcp/* and accounts/* semantics, calendar files (another worker), dream_build.md. Do not stage or commit.

# Red first
Tests with a fake ExternalToolAdapter: search/get with HTML stripped and cursor bound; create NEW and REPLY drafts return SAVED with id/thread; FORWARD => LOCAL_ONLY; missing create_draft schema field => UNSUPPORTED; ambiguous => UNKNOWN then reconcile exact match/no match; malicious send_message tool never callable; quota exhaustion on one account leaves another working; viewUrl foreign host dropped; persistent memory data purpose denied.

# Checks
uv run pytest -q tests/unit/test_v1_gmail_connector.py tests/unit/test_v1_outlook_connector.py tests/unit/test_v1_mail_drafts.py ; uv run ruff check . ; uv run ruff format --check . ; uv run pyright

# Reply
Max 10 lines: files, test counts, then LANE NOTES:.
