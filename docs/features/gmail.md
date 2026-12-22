# Gmail Connector (Official Google Workspace MCP)

## Overview
Bounded Gmail read/search and draft persistence over the official Google
Workspace MCP server contract (dream_build.md §17.2, §18.1–18.3). Transport is
the verified MCP client/catalog (`src/yantra/integrations/mcp/`); there is no
custom REST fallback, browser automation or IMAP/SMTP path. Delivery is
permanently prohibited: no send, reply-send, forward-send, label, move, trash or
deletion tool is configured.

## Status
- Implemented and unit-tested against a fake `ExternalToolAdapter`:
  `src/yantra/integrations/mail/gmail.py`.
  - `GMAIL_TOOL_SEMANTICS` configures exactly `search_threads`, `get_thread`,
    `get_message`, `list_drafts`, `get_draft` (read-only) and `create_draft`
    (reversible draft write). `update_draft` is partner-access-only and is not
    configured; FORWARD and edit attempts return `LOCAL_ONLY` / `UNSUPPORTED`
    with a manual path.
  - `ensure_ready()` refreshes the pinned catalog and requires the documented
    `create_draft` schema fields (`to`, `cc`, `bcc`, `subject`, body or
    plain/html, `replyToMessageId`, `attachments`); missing fields make create
    return `UNSUPPORTED` without any REST fallback.
  - Reads map untrusted MCP results into bounded records with HTML stripped via
    the shared stdlib extractor (`mail/html_text.py`, also used by Outlook) and
    account-bound opaque cursors. Every read checks
    `ProviderDataPolicy.check("google", "mail", purpose, destination)`;
    persistent memory purposes and unconsented remote destinations are denied.
  - `create_draft` supports NEW and REPLY (`replyToMessageId`); attachments are
    only sent when the pinned schema supports them and the caller supplies exact
    artifact digests with total bytes <= 25 MB, else `UNSUPPORTED`.
  - Response must contain a draft id; `viewUrl` is accepted only for
    `https://mail.google.com` and otherwise dropped. Ambiguous/timed-out results
    are `UNKNOWN`. `reconcile(input, created_after)` uses `list_drafts` /
    `get_draft` with exact recipients+subject+body digest matching and never
    creates a second draft.
  - Provider elicitation requirements return `DENIED` with receipt
    `provider_confirmation_required` unless a host `TrustedElicitation` callback
    approves the exact account/operation binding; consent is never fabricated.
  - Quota weights: `search_threads=10`, `list_drafts=10`; every call acquires a
    permit, `QuotaExhaustedError` is surfaced, and exhaustion disables only the
    affected account's connector (cleared on a later successful acquire).
  - `GmailDraftExecutor` implements `SealedEffectExecutor` for
    `DurableEffectCoordinator` journal A/B/C execution.
  - Delivery-negative checks: no public send/forward/reply-send method exists,
    and a malicious server advertising `send_message` stays unroutable because
    it is not in the operator allowlist and is never invoked.
- Requires live verification (not yet performed):
  - Actual official Google Workspace MCP server availability, agent-classified
    OAuth client registration/verification and live `tools/list` schemas.
  - Live narrow-scope consent (`gmail.readonly` / `gmail.drafts.create`) and
    confirmation that no send or broad `mail.google.com`/`gmail.modify` scope is
    requested.
  - Live create_draft response shapes, attachment support/limits per account,
    provider elicitation UX through the host trusted UI, real quota/backoff and
    revocation behavior.
  - Windows/macOS verification of the connector paths.

## Known Limitations
- `update_draft` is not configured (partner-access-only per provider quota
  reference); edits and forwards are local/manual only.
- Attachment upload is passed as exact digest/byte descriptors in `create_draft`
  arguments; no separate upload session handling is implemented.
- Reconciliation requires exact body content/digest match; provider-normalized
  drafts conservatively return `UNKNOWN` for user review.
