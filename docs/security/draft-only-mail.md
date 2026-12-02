# Draft-Only Mail Boundary

YANTRA reads, searches, summarizes, composes and persists authorized mail
drafts. It never delivers mail. Delivery is a non-overridable denied product
effect, not a configurable policy: no approval, skill, configuration, SDK
option, provider breadth or product edition can lift it. Final send is a manual
user action in the provider UI.

Status of this document: the policy contract and its offline tests are
implemented and tested in `src/yantra/tools/draft_policy.py` and
`tests/unit/test_v1_draft_policy.py`. Registry admission is implemented in
`ToolRegistry.register_mail_adapter` (`src/yantra/tools/registry.py`) with
focused coverage in `tests/unit/test_v1_draft_registry.py`; it refuses
prohibited and unclassified operations before mutation and quarantines draft
writes. Connector transport, atomic durable occurrence debit and dispatch claims
are not implemented here and remain P05/P08 work. No connector adapter is wired
to this contract yet.

## Non-overridable denial

Prohibited operation classes are rejected before any account, grant, epoch or
approval field is examined:

    deliver, scheduled_delivery       -> denied_delivery
    automated_reply, automated_forward,
    bulk_delivery, smtp_submit        -> denied_delivery
    alternate_delivery                -> denied_alternate_delivery
    mailbox_mutation                  -> denied_mailbox_mutation
    calendar_invitation               -> denied_calendar_separate_authorization
    ambiguous_write                   -> denied_ambiguous_write
    unclassified                      -> denied_unclassified_operation

Because the check precedes grant evaluation, a fully matching routine grant, a
current policy/grant epoch and a claimed provider approval all leave the denial
unchanged. The tests assert exactly that for every prohibited kind.

`MAILBOX_MUTATION` covers deletion, move, label, archive and comparable mailbox
writes; these are denied by default rather than grantable. `ALTERNATE_DELIVERY`
covers the same intent reached through another connector or host automation, so
avoiding the Gmail or Graph send route does not create an approval path.

`CALENDAR_INVITATION` is enumerated only so the attempt is representable and
recorded. Calendar invitations keep their own calendar-specific preview and
grant; mail authority never authorizes them.

## Closed classification

`MailOperationKind` is a closed enumeration. A classification always comes from
a trusted adapter registration (`MailAdapterRegistration`), never from a model or
from an arbitrary name string. `MailAdapterRegistration.kind_for` resolves names
by exact string equality against the registered table and returns
`UNCLASSIFIED` otherwise: no normalization, prefix, substring or provider
reference-name inference. A model-proposed tool name is recorded on the operation
for audit and is never consulted for classification, so `gmail.drafts.create`,
`create_draft`, `mail.draft.create.send` and `MAIL.DRAFT.CREATE` all classify as
unclassified unless an adapter registered that exact name.

`reported_tool_name` is nevertheless included in the operation digest, so a
dispatch binding cannot be replayed against a different tool identity than the
one that was evaluated.

## Registry admission

`ToolRegistry.register_mail_adapter` is the only entry point that gives a tool
mail semantics. It takes one `MailAdapterRegistration`, the definitions the
adapter supplies and the exact account this host is configured to connect, and
admits the batch atomically:

- a definition whose exact name the registration did not classify is refused as
  unclassified, even when the name looks like a draft, search or send method;
- a definition the registration classifies as any prohibited kind is refused, so
  delivery, alternate delivery, mailbox mutation, calendar invitation and
  ambiguous writes can never be registered, listed or exported;
- a classified read must declare `read_only`; a classified draft write must
  declare `reversible` and at least one permission scope. `unknown`,
  `irreversible` or mismatched declarations are refused, so undeclared external
  write semantics deny instead of passing as a read or a draft;
- the registration account must equal the configured account exactly, so an
  adapter cannot widen the account surface by being registered against the wrong
  host configuration.

Every definition in a batch is validated before the registry is mutated, so one
refused entry leaves the registry unchanged: nothing is half-registered and
nothing is advertised. `export_provider_schemas()` therefore never contains a
prohibited operation.

Admitted reads are registered normally and become executable and visible.
Admitted **draft writes are quarantined**: the definition is recorded in
`mail_admissions()` as `QUARANTINED`, but `get()` raises `ToolNotFoundError`,
`list()` omits it, and neither the provider schema export nor the local executor
can reach it. Durable occurrence debit, single-use dispatch claims and journal
reconciliation (P05/P08) do not exist yet, so no process-local path may dispatch
a draft write. Registering the same name through the ordinary `register()` entry
point is refused as a duplicate, so quarantine cannot be bypassed that way. The
definition is retained only so a later journal-mediated adapter can be wired to
the same declared name.

`register()` remains the ordinary trusted-code entry point for local callables. A
trusted adapter that never calls `register_mail_adapter` is outside this
classification entirely; that is the documented trusted-code residual below, not
something this registry can close on its own. Skills, schedules, MCP servers and
connector integrations must reach mail through `register_mail_adapter` to
inherit these rules.

## Admitted operations

Reads (`search_threads`, `read_thread`, `read_message`, `read_attachment`,
`list_drafts`, `get_draft`) are admitted with an exact account match. They carry
no draft composition fields: no purpose, recipients, attachments or grant
reference.

Draft writes (`create_draft`, `update_draft`) additionally require a bounded
routine grant. `update_draft` requires an opaque, verified draft object
identifier and `create_draft` must not address an existing draft.

## Routine draft grant

`MailDraftGrant` is a versioned, immutable record bounded by:

    account, purpose
    operations          only create_draft / update_draft (closed enum)
    recipients          exact canonical address allowlist
    attachment_sha256   exact content digests
    max_attachment_bytes
    issued_at, expires_at
    policy_version, epoch
    max_occurrences, occurrences_used

A grant cannot name a delivery operation: `MailDraftOperation` contains only the
two draft operations, so a prohibited kind is not expressible in a grant.

Evaluation order for a draft write, each step failing closed:

1. missing grant -> `denied_missing_grant`
2. policy version mismatch -> `denied_policy_version`
3. grant account mismatch -> `denied_account_mismatch`
4. grant version mismatch -> `denied_grant_version`
5. epoch below the context epoch -> `denied_grant_revoked`
6. epoch above the context epoch -> `denied_grant_epoch_unknown`
7. clock before `issued_at` -> `denied_grant_not_yet_valid`
8. clock at or after `expires_at` -> `denied_grant_expired`
9. operation not in the grant -> `denied_operation_not_granted`
10. purpose differs -> `denied_purpose`
11. requested recipients not a subset of the allowlist -> `denied_recipient`
12. attachment digest not allowed, or total bytes over the cap -> `denied_attachment`
13. used occurrences at the maximum -> `denied_grant_count`

Recipients are the union of to/cc/bcc: every requested address must appear in the
allowlist, and a grant with no recipients admits only a draft with no recipients.
No reply-all or new recipient is inferred. Attachment identity is the content
digest and size; paths and display names carry no authority. A request that
changes account, recipient, attachment, purpose, operation, expiry, version,
epoch or count relative to the grant is denied and needs trusted review or a new
grant, not a broader policy.

`approval_present` is accepted in the evaluation context for audit realism but is
never consulted: provider approval or elicitation is additional evidence and
cannot substitute for local authorization, so an approval without a grant is
`denied_missing_grant`.

## A grant is not dispatch authority

`MailAuthorizationDecision` pins `durable_occurrence_debit` and
`dispatch_claim_issued` to `False` and rejects any instance that sets them, so a
decision cannot be misread as an executed call. Evaluation is pure: it does not
mutate `occurrences_used`, issue a claim, or contact a provider. Each provider
draft write must later receive a durable effect identifier and a single-use
dispatch claim (P05/P08), and adapters must still mediate transport, path and
capability. Until then, the admitted decision authorizes nothing on its own.

## Residual trust limits and open integration

This boundary governs operations routed through YANTRA. Third-party code, an
external client or a user acting outside YANTRA's controlled boundaries can
still send mail; YANTRA must not claim perfect prevention. Browser and
computer-control paths must deny mail-send targets, generic HTTP/MCP tools must
use semantic allowlists where opaque writes deny, and shell/worker network and
credential scope must keep mail APIs and SMTP out of reach. None of those
mediations are implemented in this module.

Open integration work:

- Gmail and Microsoft Graph adapters that supply the trusted registration and
  bind `MailOperation` to an exact account and draft object (P05/P06). No adapter
  calls `register_mail_adapter` yet.
- Durable occurrence debit, single-use claims, journal and reconciliation of
  ambiguous draft creation (P05/P08). Until they exist, registered draft writes
  stay quarantined and cannot be resolved for execution.
- Connector-level rejection of delivery endpoints and non-draft mailbox routes.
- Skills, schedules, MCP servers and other tool sources that expose mail must be
  validated through the same `register_mail_adapter` entry rather than the plain
  trusted-code `register()` path; that wiring does not exist yet.
- Export of the mail contracts and registry admission types from `yantra.tools`
  once the adapter surface lands; only the module-level import paths exist
  today.

Each admitted adapter definition binds the same explicit owner for the
registration. The runtime checks that owner before advertising or dispatching it.
