# Outlook Mail Connector (Microsoft Graph)

## Overview
Bounded Microsoft Graph v1.0 Outlook mail connector for mailbox read/search and
provider-side draft persistence only (dream_build.md §18.2, §19.1–19.3). There is
no email delivery capability and no delivery state.

## Status
- Implemented and unit-tested against a mocked HTTP transport:
  `src/yantra/integrations/mail/drafts.py`,
  `src/yantra/integrations/mail/outlook.py`.
  - Normalized `MailDraftInput` / `MailDraftResult` / `DraftState` shared with
    the future Gmail connector (no `SENT` or `DELIVERED` state).
  - Bounded search/get with minimal `$select`, validated same-origin
    `@odata.nextLink` pagination and opaque account-bound cursors.
  - NEW, REPLY (`createReply`) and FORWARD (`createForward`) draft creation with
    `isDraft` and id validation; draft update with `isDraft` confirmation,
    `changeKey` comparison and `If-Match` conditional PATCH.
  - Internal route guard refusing send/sendMail/reply/replyAll/forward/move/copy
    and DELETE (and any non GET/POST/PATCH method) before token, quota or HTTP.
  - `Mail.Send` refused at binding validation; drafts require `Mail.ReadWrite`.
  - Quota permit per request; 429 records `Retry-After` on the permit.
  - Timeout/transport failure after dispatch is `UNKNOWN`; reconciliation
    requires exact subject + recipients + body digest match and never creates a
    second draft; Graph 503 returns `LOCAL_ONLY` with `content_ref`.
  - Untrusted HTML is reduced to plain text via a stdlib `HTMLParser` extractor
    with no remote fetches and no link following.
  - `OutlookDraftExecutor` implements `SealedEffectExecutor` for
    `DurableEffectCoordinator` journal A/B/C execution.
- Requires live verification (not yet performed):
  - Real Entra delegated consent for personal and organizational accounts
    (confirming `Mail.Send` is absent from the OAuth request).
  - Live draft creation/edit conflict behavior, web link validation, attachment
    upload sessions (not implemented; attachment references currently return
    `UNSUPPORTED`), revocation handling and real tenant quota pressure.
  - Windows/macOS cross-platform verification of the connector paths.

## Known Limitations
- Attachments are not implemented; non-empty `attachment_refs` yields
  `UNSUPPORTED` without any provider call.
- Reconciliation compares exact body content; provider-normalized bodies may
  not match and will conservatively return `UNKNOWN` for user review.
- Read-only bindings (Mail.Read) cannot create or edit drafts and receive
  `DENIED`.
