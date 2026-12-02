"""Non-overridable draft-only authorization boundary for mail.

Mail delivery is a denied product effect, not a configurable policy choice. This
module defines the closed operation classification a trusted connector adapter
supplies, the bounded routine draft grant, and a pure decision helper. It is
deliberately independent of any connector transport: it never sends, reads a
live mailbox, holds credentials, performs I/O or consults a clock.

Three rules are structural rather than conventional:

* Operation classification is a closed enumeration resolved from an adapter
  registration by exact name. A model-proposed tool name, or a name string that
  merely resembles a draft operation, classifies as ``UNCLASSIFIED`` and is
  denied.
* Prohibited kinds are denied before any grant, account or approval field is
  examined. No approval, configuration or grant can lift that denial.
* An admitted decision is policy-only. It carries neither a durable occurrence
  debit nor a dispatch claim, so a grant record by itself cannot cause a call.
  Atomic durable debit and single-use dispatch claims remain P05/P08 work.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Final
from uuid import UUID

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StringConstraints,
    ValidationInfo,
    field_validator,
    model_validator,
)

from yantra.core.serialization import canonical_json_digest
from yantra.tools.policy import AccountRef, PolicyEffect, PolicyVersion, Sha256Digest

__all__ = [
    "ADMITTED_MAIL_OPERATIONS",
    "MAIL_DRAFT_WRITE_OPERATIONS",
    "MAIL_READ_OPERATIONS",
    "MAX_MAIL_ATTACHMENT_BYTES",
    "PROHIBITED_MAIL_OPERATIONS",
    "MailAdapterRegistration",
    "MailAttachmentDescriptor",
    "MailAuthorizationContext",
    "MailAuthorizationDecision",
    "MailAuthorizationReason",
    "MailDraftGrant",
    "MailDraftObjectId",
    "MailDraftOperation",
    "MailOperation",
    "MailOperationKind",
    "MailProvider",
    "RegisteredMailOperation",
    "authorize_mail_operation",
    "mail_operation_digest",
]

# Local conservative upper bound for one draft's attachments. Provider limits are
# narrower or equal in documented references; adapters still enforce their own.
MAX_MAIL_ATTACHMENT_BYTES: Final = 26_214_400

_MAIL_ADDRESS_PATTERN: Final = (
    r"^[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*@"
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$"
)
_TOOL_NAME_PATTERN: Final = r"^[A-Za-z][A-Za-z0-9_.-]{0,127}$"
_DRAFT_OBJECT_PATTERN: Final = r"^[A-Za-z0-9][A-Za-z0-9._:@+=,-]{0,255}$"
_PURPOSE_PATTERN: Final = r"^[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*$"

MailAddress = Annotated[
    str,
    StringConstraints(min_length=3, max_length=254, pattern=_MAIL_ADDRESS_PATTERN),
]

PurposeRef = Annotated[
    str,
    StringConstraints(min_length=1, max_length=64, pattern=_PURPOSE_PATTERN),
]

MailDraftObjectId = Annotated[
    str,
    StringConstraints(min_length=1, max_length=256, pattern=_DRAFT_OBJECT_PATTERN),
]


class MailProvider(StrEnum):
    """Transport families whose adapters may classify mail operations."""

    GMAIL = "gmail"
    MICROSOFT_GRAPH = "microsoft_graph"


class MailOperationKind(StrEnum):
    """Closed classification of one mail operation, decided by a trusted adapter.

    Members are either admitted (reads, draft creation, draft editing) or
    prohibited. Prohibited members exist so a denial is representable and can be
    recorded without inventing an authority path.
    """

    SEARCH_THREADS = "search_threads"
    READ_THREAD = "read_thread"
    READ_MESSAGE = "read_message"
    READ_ATTACHMENT = "read_attachment"
    LIST_DRAFTS = "list_drafts"
    GET_DRAFT = "get_draft"
    CREATE_DRAFT = "create_draft"
    UPDATE_DRAFT = "update_draft"

    DELIVER = "deliver"
    SCHEDULED_DELIVERY = "scheduled_delivery"
    AUTOMATED_REPLY = "automated_reply"
    AUTOMATED_FORWARD = "automated_forward"
    BULK_DELIVERY = "bulk_delivery"
    SMTP_SUBMIT = "smtp_submit"
    ALTERNATE_DELIVERY = "alternate_delivery"
    MAILBOX_MUTATION = "mailbox_mutation"
    CALENDAR_INVITATION = "calendar_invitation"
    AMBIGUOUS_WRITE = "ambiguous_write"
    UNCLASSIFIED = "unclassified"


class MailDraftOperation(StrEnum):
    """The only operations a routine draft grant can ever name."""

    CREATE_DRAFT = "create_draft"
    UPDATE_DRAFT = "update_draft"


MAIL_READ_OPERATIONS: Final[frozenset[MailOperationKind]] = frozenset(
    {
        MailOperationKind.SEARCH_THREADS,
        MailOperationKind.READ_THREAD,
        MailOperationKind.READ_MESSAGE,
        MailOperationKind.READ_ATTACHMENT,
        MailOperationKind.LIST_DRAFTS,
        MailOperationKind.GET_DRAFT,
    }
)

MAIL_DRAFT_WRITE_OPERATIONS: Final[frozenset[MailOperationKind]] = frozenset(
    {MailOperationKind.CREATE_DRAFT, MailOperationKind.UPDATE_DRAFT}
)

ADMITTED_MAIL_OPERATIONS: Final[frozenset[MailOperationKind]] = (
    MAIL_READ_OPERATIONS | MAIL_DRAFT_WRITE_OPERATIONS
)

PROHIBITED_MAIL_OPERATIONS: Final[frozenset[MailOperationKind]] = (
    frozenset(MailOperationKind) - ADMITTED_MAIL_OPERATIONS
)

_DRAFT_KIND_MAP: Final[dict[MailOperationKind, MailDraftOperation]] = {
    MailOperationKind.CREATE_DRAFT: MailDraftOperation.CREATE_DRAFT,
    MailOperationKind.UPDATE_DRAFT: MailDraftOperation.UPDATE_DRAFT,
}


class MailAuthorizationReason(StrEnum):
    """Bounded machine-readable outcome of a mail authorization check."""

    ADMITTED = "admitted"

    DENIED_DELIVERY = "denied_delivery"
    DENIED_ALTERNATE_DELIVERY = "denied_alternate_delivery"
    DENIED_MAILBOX_MUTATION = "denied_mailbox_mutation"
    DENIED_CALENDAR_SEPARATE_AUTHORIZATION = "denied_calendar_separate_authorization"
    DENIED_UNCLASSIFIED_OPERATION = "denied_unclassified_operation"
    DENIED_AMBIGUOUS_WRITE = "denied_ambiguous_write"

    DENIED_ACCOUNT_MISMATCH = "denied_account_mismatch"
    DENIED_MISSING_GRANT = "denied_missing_grant"
    DENIED_POLICY_VERSION = "denied_policy_version"
    DENIED_GRANT_REVOKED = "denied_grant_revoked"
    DENIED_GRANT_EPOCH_UNKNOWN = "denied_grant_epoch_unknown"
    DENIED_GRANT_VERSION = "denied_grant_version"
    DENIED_GRANT_NOT_YET_VALID = "denied_grant_not_yet_valid"
    DENIED_GRANT_EXPIRED = "denied_grant_expired"
    DENIED_OPERATION_NOT_GRANTED = "denied_operation_not_granted"
    DENIED_PURPOSE = "denied_purpose"
    DENIED_RECIPIENT = "denied_recipient"
    DENIED_ATTACHMENT = "denied_attachment"
    DENIED_GRANT_COUNT = "denied_grant_count"


_PROHIBITED_REASONS: Final[dict[MailOperationKind, MailAuthorizationReason]] = {
    MailOperationKind.DELIVER: MailAuthorizationReason.DENIED_DELIVERY,
    MailOperationKind.SCHEDULED_DELIVERY: MailAuthorizationReason.DENIED_DELIVERY,
    MailOperationKind.AUTOMATED_REPLY: MailAuthorizationReason.DENIED_DELIVERY,
    MailOperationKind.AUTOMATED_FORWARD: MailAuthorizationReason.DENIED_DELIVERY,
    MailOperationKind.BULK_DELIVERY: MailAuthorizationReason.DENIED_DELIVERY,
    MailOperationKind.SMTP_SUBMIT: MailAuthorizationReason.DENIED_DELIVERY,
    MailOperationKind.ALTERNATE_DELIVERY: MailAuthorizationReason.DENIED_ALTERNATE_DELIVERY,
    MailOperationKind.MAILBOX_MUTATION: MailAuthorizationReason.DENIED_MAILBOX_MUTATION,
    MailOperationKind.CALENDAR_INVITATION: (
        MailAuthorizationReason.DENIED_CALENDAR_SEPARATE_AUTHORIZATION
    ),
    MailOperationKind.AMBIGUOUS_WRITE: MailAuthorizationReason.DENIED_AMBIGUOUS_WRITE,
    MailOperationKind.UNCLASSIFIED: MailAuthorizationReason.DENIED_UNCLASSIFIED_OPERATION,
}

if set(_PROHIBITED_REASONS) != set(PROHIBITED_MAIL_OPERATIONS):
    raise RuntimeError("mail operation classification and denial reasons diverged")


def _require_aware(value: datetime, field: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be timezone-aware")
    return value


class MailAttachmentDescriptor(BaseModel):
    """Exact attachment identity by content digest and size; paths and names unused."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    content_sha256: Sha256Digest
    byte_size: int = Field(strict=True, ge=0, le=MAX_MAIL_ATTACHMENT_BYTES)


class MailOperation(BaseModel):
    """One classified mail operation; never derived from model-supplied arguments."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: MailOperationKind
    account: AccountRef
    purpose: PurposeRef | None = None
    recipients: frozenset[MailAddress] = Field(default=frozenset(), max_length=256)
    attachments: tuple[MailAttachmentDescriptor, ...] = Field(default=(), max_length=64)
    draft_object_id: MailDraftObjectId | None = None
    grant_version: int | None = Field(default=None, strict=True, ge=1, le=2_147_483_647)
    reported_tool_name: str | None = Field(default=None, pattern=_TOOL_NAME_PATTERN)

    @model_validator(mode="after")
    def shape_matches_kind(self) -> MailOperation:
        if self.kind in _DRAFT_KIND_MAP:
            if self.purpose is None or self.grant_version is None:
                raise ValueError("draft operations require a purpose and a grant version")
            if self.kind is MailOperationKind.UPDATE_DRAFT:
                if self.draft_object_id is None:
                    raise ValueError("draft edits require a verified draft object")
            elif self.draft_object_id is not None:
                raise ValueError("draft creation must not address an existing draft")
            return self
        if self.draft_object_id is not None or self.grant_version is not None:
            raise ValueError("non-draft operations must not carry draft grant fields")
        if self.kind in MAIL_READ_OPERATIONS and (
            self.purpose is not None or self.recipients or self.attachments
        ):
            raise ValueError("read operations carry no draft composition fields")
        return self


class MailDraftGrant(BaseModel):
    """Bounded, versioned owner-authorized draft grant.

    The grant is a record of limits, not an executable capability. Evaluating it
    yields a policy decision; it never debits an occurrence or issues a claim.
    ``occurrences_used`` is trusted-host state, conservative and monotonic.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    grant_id: UUID
    version: int = Field(strict=True, ge=1, le=2_147_483_647)
    account: AccountRef
    purpose: PurposeRef
    operations: frozenset[MailDraftOperation]
    recipients: frozenset[MailAddress] = Field(default=frozenset(), max_length=256)
    attachment_sha256: frozenset[Sha256Digest] = Field(default=frozenset(), max_length=64)
    max_attachment_bytes: int = Field(default=0, strict=True, ge=0, le=MAX_MAIL_ATTACHMENT_BYTES)
    issued_at: datetime
    expires_at: datetime
    policy_version: PolicyVersion
    epoch: int = Field(strict=True, ge=0)
    max_occurrences: int = Field(strict=True, ge=1, le=1_000)
    occurrences_used: int = Field(default=0, strict=True, ge=0)

    @field_validator("issued_at", "expires_at")
    @classmethod
    def timestamps_are_aware(cls, value: datetime, info: ValidationInfo) -> datetime:
        return _require_aware(value, str(info.field_name))

    @model_validator(mode="after")
    def grant_is_draft_only_and_consistent(self) -> MailDraftGrant:
        if not self.operations:
            raise ValueError("a draft grant must admit at least one draft operation")
        if self.expires_at <= self.issued_at:
            raise ValueError("draft grant expiry must follow its issue time")
        if self.occurrences_used > self.max_occurrences:
            raise ValueError("draft grant usage exceeds its maximum count")
        return self


class MailAuthorizationContext(BaseModel):
    """Trusted host state for one evaluation: exact account, policy identity, time."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    account: AccountRef
    policy_version: PolicyVersion
    grant_epoch: int = Field(strict=True, ge=0)
    now: datetime

    # Provider approval or elicitation is additional evidence only. It is
    # recorded here so callers cannot smuggle it in as authority.
    approval_present: bool = False

    @field_validator("now")
    @classmethod
    def clock_is_aware(cls, value: datetime) -> datetime:
        return _require_aware(value, "now")


class MailAuthorizationDecision(BaseModel):
    """Conservative outcome bound to a policy version and operation digest."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    effect: PolicyEffect
    reason: MailAuthorizationReason
    kind: MailOperationKind
    policy_version: PolicyVersion
    operation_digest: Sha256Digest
    grant_id: UUID | None = None
    grant_version: int | None = None
    durable_occurrence_debit: bool = False
    dispatch_claim_issued: bool = False

    @model_validator(mode="after")
    def decision_is_conservative(self) -> MailAuthorizationDecision:
        if self.durable_occurrence_debit or self.dispatch_claim_issued:
            raise ValueError("this contract cannot debit occurrences or issue dispatch claims")
        admitted = self.effect is PolicyEffect.ALLOW
        if admitted != (self.reason is MailAuthorizationReason.ADMITTED):
            raise ValueError("only an admitted decision may allow the operation")
        if admitted and self.kind not in ADMITTED_MAIL_OPERATIONS:
            raise ValueError("prohibited mail operations cannot be admitted")
        if admitted and self.kind in _DRAFT_KIND_MAP:
            if self.grant_id is None or self.grant_version is None:
                raise ValueError("an admitted draft write must cite its exact grant")
        if admitted and self.kind in MAIL_READ_OPERATIONS:
            if self.grant_id is not None or self.grant_version is not None:
                raise ValueError("an admitted read decision cites no draft grant")
        return self


class RegisteredMailOperation(BaseModel):
    """One exact tool name mapped to an adapter-declared operation kind."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    tool_name: str = Field(pattern=_TOOL_NAME_PATTERN)
    kind: MailOperationKind


class MailAdapterRegistration(BaseModel):
    """Trusted connector registration; the sole source of operation classification.

    Resolution is exact string equality against the registered table. No
    normalization, prefix, substring or provider-reference inference is
    performed: a name the adapter did not register is ``UNCLASSIFIED``.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: MailProvider
    account: AccountRef
    operations: tuple[RegisteredMailOperation, ...] = Field(default=(), max_length=256)

    @model_validator(mode="after")
    def names_are_unique(self) -> MailAdapterRegistration:
        names = [entry.tool_name for entry in self.operations]
        if len(names) != len(set(names)):
            raise ValueError("adapter registrations must not repeat a tool name")
        return self

    def kind_for(self, tool_name: str) -> MailOperationKind:
        """Return the registered kind, or ``UNCLASSIFIED`` for any other name."""
        for entry in self.operations:
            if entry.tool_name == tool_name:
                return entry.kind
        return MailOperationKind.UNCLASSIFIED


def mail_operation_digest(operation: MailOperation, policy_version: PolicyVersion) -> Sha256Digest:
    """Return the canonical digest binding approval and dispatch to one operation."""
    attachment_payload: list[JsonValue] = [
        {"byte_size": item.byte_size, "content_sha256": item.content_sha256}
        for item in sorted(
            operation.attachments, key=lambda item: (item.content_sha256, item.byte_size)
        )
    ]
    payload: dict[str, JsonValue] = {
        "account": operation.account,
        "attachments": attachment_payload,
        "draft_object_id": operation.draft_object_id,
        "grant_version": operation.grant_version,
        "kind": operation.kind.value,
        "policy_version": policy_version,
        "purpose": operation.purpose,
        "recipients": [address for address in sorted(operation.recipients)],
        "reported_tool_name": operation.reported_tool_name,
    }
    return canonical_json_digest(payload, schema_version="mail.operation/1")


def authorize_mail_operation(
    operation: MailOperation,
    context: MailAuthorizationContext,
    grant: MailDraftGrant | None = None,
) -> MailAuthorizationDecision:
    """Decide one mail operation.

    Prohibited kinds are rejected first, so an account mismatch, a valid grant or
    a claimed approval can never change the outcome. Reads need only an exact
    account. Draft writes need a matching bounded grant; ``approval_present`` is
    never consulted for admission because provider approval is additional
    evidence, not local authority.
    """
    digest = mail_operation_digest(operation, context.policy_version)

    def deny(
        reason: MailAuthorizationReason,
        *,
        cited: MailDraftGrant | None = None,
    ) -> MailAuthorizationDecision:
        return MailAuthorizationDecision(
            effect=PolicyEffect.DENY,
            reason=reason,
            kind=operation.kind,
            policy_version=context.policy_version,
            operation_digest=digest,
            grant_id=None if cited is None else cited.grant_id,
            grant_version=None if cited is None else cited.version,
        )

    prohibited = _PROHIBITED_REASONS.get(operation.kind)
    if prohibited is not None:
        return deny(prohibited)

    if operation.account != context.account:
        return deny(MailAuthorizationReason.DENIED_ACCOUNT_MISMATCH)

    if operation.kind in MAIL_READ_OPERATIONS:
        return MailAuthorizationDecision(
            effect=PolicyEffect.ALLOW,
            reason=MailAuthorizationReason.ADMITTED,
            kind=operation.kind,
            policy_version=context.policy_version,
            operation_digest=digest,
        )

    draft_operation = _DRAFT_KIND_MAP[operation.kind]
    if grant is None:
        return deny(MailAuthorizationReason.DENIED_MISSING_GRANT)
    if grant.policy_version != context.policy_version:
        return deny(MailAuthorizationReason.DENIED_POLICY_VERSION, cited=grant)
    if grant.account != operation.account:
        return deny(MailAuthorizationReason.DENIED_ACCOUNT_MISMATCH, cited=grant)
    if grant.version != operation.grant_version:
        return deny(MailAuthorizationReason.DENIED_GRANT_VERSION, cited=grant)
    if grant.epoch < context.grant_epoch:
        return deny(MailAuthorizationReason.DENIED_GRANT_REVOKED, cited=grant)
    if grant.epoch > context.grant_epoch:
        return deny(MailAuthorizationReason.DENIED_GRANT_EPOCH_UNKNOWN, cited=grant)
    if context.now < grant.issued_at:
        return deny(MailAuthorizationReason.DENIED_GRANT_NOT_YET_VALID, cited=grant)
    if context.now >= grant.expires_at:
        return deny(MailAuthorizationReason.DENIED_GRANT_EXPIRED, cited=grant)
    if draft_operation not in grant.operations:
        return deny(MailAuthorizationReason.DENIED_OPERATION_NOT_GRANTED, cited=grant)
    if operation.purpose != grant.purpose:
        return deny(MailAuthorizationReason.DENIED_PURPOSE, cited=grant)
    if not operation.recipients <= grant.recipients:
        return deny(MailAuthorizationReason.DENIED_RECIPIENT, cited=grant)

    attachment_bytes = 0
    for attachment in operation.attachments:
        if attachment.content_sha256 not in grant.attachment_sha256:
            return deny(MailAuthorizationReason.DENIED_ATTACHMENT, cited=grant)
        attachment_bytes += attachment.byte_size
    if attachment_bytes > grant.max_attachment_bytes:
        return deny(MailAuthorizationReason.DENIED_ATTACHMENT, cited=grant)

    if grant.occurrences_used >= grant.max_occurrences:
        return deny(MailAuthorizationReason.DENIED_GRANT_COUNT, cited=grant)

    return MailAuthorizationDecision(
        effect=PolicyEffect.ALLOW,
        reason=MailAuthorizationReason.ADMITTED,
        kind=operation.kind,
        policy_version=context.policy_version,
        operation_digest=digest,
        grant_id=grant.grant_id,
        grant_version=grant.version,
    )
