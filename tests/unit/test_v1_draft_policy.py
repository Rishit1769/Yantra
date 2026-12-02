"""Offline contract tests for the draft-only mail authorization boundary.

Fixtures are synthetic: no provider account, credential or network path is used.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from pydantic import ValidationError

from yantra.tools.draft_policy import (
    ADMITTED_MAIL_OPERATIONS,
    MAIL_DRAFT_WRITE_OPERATIONS,
    PROHIBITED_MAIL_OPERATIONS,
    MailAdapterRegistration,
    MailAttachmentDescriptor,
    MailAuthorizationContext,
    MailAuthorizationReason,
    MailDraftGrant,
    MailDraftOperation,
    MailOperation,
    MailOperationKind,
    MailProvider,
    RegisteredMailOperation,
    authorize_mail_operation,
    mail_operation_digest,
)
from yantra.tools.policy import PolicyEffect

ACCOUNT = "fixture-acct-personal"
OTHER_ACCOUNT = "fixture-acct-work"
POLICY_VERSION = "v1"
GRANT_EPOCH = 4
NOW = datetime(2026, 3, 1, 12, 0, tzinfo=UTC)
ISSUED_AT = NOW - timedelta(hours=6)
EXPIRES_AT = NOW + timedelta(hours=6)

RECIPIENT = "colleague@example.test"
OTHER_RECIPIENT = "stranger@example.test"
ATTACHMENT_DIGEST = "a" * 64
OTHER_ATTACHMENT_DIGEST = "b" * 64
MAX_ATTACHMENT_BYTES = 26_214_400


def context(**overrides: object) -> MailAuthorizationContext:
    values: dict[str, object] = {
        "account": ACCOUNT,
        "policy_version": POLICY_VERSION,
        "grant_epoch": GRANT_EPOCH,
        "now": NOW,
    }
    values.update(overrides)
    return MailAuthorizationContext.model_validate(values)


def grant(**overrides: object) -> MailDraftGrant:
    values: dict[str, object] = {
        "grant_id": uuid4(),
        "version": 2,
        "account": ACCOUNT,
        "purpose": "support-reply",
        "operations": frozenset({MailDraftOperation.CREATE_DRAFT, MailDraftOperation.UPDATE_DRAFT}),
        "recipients": frozenset({RECIPIENT}),
        "attachment_sha256": frozenset({ATTACHMENT_DIGEST}),
        "max_attachment_bytes": 4_096,
        "issued_at": ISSUED_AT,
        "expires_at": EXPIRES_AT,
        "policy_version": POLICY_VERSION,
        "epoch": GRANT_EPOCH,
        "max_occurrences": 3,
        "occurrences_used": 0,
    }
    values.update(overrides)
    return MailDraftGrant.model_validate(values)


def create_draft(**overrides: object) -> MailOperation:
    values: dict[str, object] = {
        "kind": MailOperationKind.CREATE_DRAFT,
        "account": ACCOUNT,
        "purpose": "support-reply",
        "recipients": frozenset({RECIPIENT}),
        "grant_version": 2,
    }
    values.update(overrides)
    return MailOperation.model_validate(values)


def update_draft(**overrides: object) -> MailOperation:
    values: dict[str, object] = {
        "kind": MailOperationKind.UPDATE_DRAFT,
        "account": ACCOUNT,
        "purpose": "support-reply",
        "recipients": frozenset({RECIPIENT}),
        "draft_object_id": "draft-fixture-1",
        "grant_version": 2,
    }
    values.update(overrides)
    return MailOperation.model_validate(values)


def read_operation(kind: MailOperationKind = MailOperationKind.READ_THREAD) -> MailOperation:
    return MailOperation(kind=kind, account=ACCOUNT)


def assert_denied(
    operation: MailOperation,
    *,
    reason: MailAuthorizationReason,
    auth_context: MailAuthorizationContext | None = None,
    draft_grant: MailDraftGrant | None = None,
) -> None:
    decision = authorize_mail_operation(
        operation, context() if auth_context is None else auth_context, draft_grant
    )
    assert decision.effect is PolicyEffect.DENY
    assert decision.reason is reason


# --- closed classification ---------------------------------------------------------


def test_operation_kind_is_a_closed_set() -> None:
    assert set(MailOperationKind) == ADMITTED_MAIL_OPERATIONS | PROHIBITED_MAIL_OPERATIONS
    assert not ADMITTED_MAIL_OPERATIONS & PROHIBITED_MAIL_OPERATIONS
    assert PROHIBITED_MAIL_OPERATIONS
    with pytest.raises(ValidationError):
        MailOperation.model_validate({"kind": "send_mail", "account": ACCOUNT})


def test_arbitrary_lowercase_string_is_not_accepted_as_a_kind() -> None:
    with pytest.raises(ValidationError):
        MailOperation.model_validate({"kind": "draft_send", "account": ACCOUNT})


def test_grant_cannot_name_a_delivery_operation() -> None:
    with pytest.raises(ValidationError):
        grant(operations=frozenset({"deliver"}))


def test_registration_classification_is_exact_and_never_inferred() -> None:
    registration = MailAdapterRegistration(
        provider=MailProvider.GMAIL,
        account=ACCOUNT,
        operations=(
            RegisteredMailOperation(
                tool_name="mail.thread.read", kind=MailOperationKind.READ_THREAD
            ),
            RegisteredMailOperation(
                tool_name="mail.draft.create", kind=MailOperationKind.CREATE_DRAFT
            ),
        ),
    )
    assert registration.kind_for("mail.draft.create") is MailOperationKind.CREATE_DRAFT
    assert registration.kind_for("mail.thread.read") is MailOperationKind.READ_THREAD
    # Model-proposed names, near-matches and provider reference names classify nothing.
    for unregistered in (
        "gmail.drafts.create",
        "create_draft",
        "mail.draft.create.send",
        "mail.draft.create ",
        "MAIL.DRAFT.CREATE",
    ):
        assert registration.kind_for(unregistered) is MailOperationKind.UNCLASSIFIED


def test_registration_rejects_duplicate_tool_names() -> None:
    with pytest.raises(ValidationError):
        MailAdapterRegistration(
            provider=MailProvider.GMAIL,
            account=ACCOUNT,
            operations=(
                RegisteredMailOperation(tool_name="mail.a", kind=MailOperationKind.READ_THREAD),
                RegisteredMailOperation(tool_name="mail.a", kind=MailOperationKind.CREATE_DRAFT),
            ),
        )


# --- non-overridable denial --------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "reason"),
    [
        (MailOperationKind.DELIVER, MailAuthorizationReason.DENIED_DELIVERY),
        (MailOperationKind.SCHEDULED_DELIVERY, MailAuthorizationReason.DENIED_DELIVERY),
        (MailOperationKind.AUTOMATED_REPLY, MailAuthorizationReason.DENIED_DELIVERY),
        (MailOperationKind.AUTOMATED_FORWARD, MailAuthorizationReason.DENIED_DELIVERY),
        (MailOperationKind.BULK_DELIVERY, MailAuthorizationReason.DENIED_DELIVERY),
        (MailOperationKind.SMTP_SUBMIT, MailAuthorizationReason.DENIED_DELIVERY),
        (MailOperationKind.ALTERNATE_DELIVERY, MailAuthorizationReason.DENIED_ALTERNATE_DELIVERY),
        (MailOperationKind.MAILBOX_MUTATION, MailAuthorizationReason.DENIED_MAILBOX_MUTATION),
        (
            MailOperationKind.CALENDAR_INVITATION,
            MailAuthorizationReason.DENIED_CALENDAR_SEPARATE_AUTHORIZATION,
        ),
        (MailOperationKind.AMBIGUOUS_WRITE, MailAuthorizationReason.DENIED_AMBIGUOUS_WRITE),
        (MailOperationKind.UNCLASSIFIED, MailAuthorizationReason.DENIED_UNCLASSIFIED_OPERATION),
    ],
)
def test_prohibited_operations_are_denied_under_every_available_authority(
    kind: MailOperationKind, reason: MailAuthorizationReason
) -> None:
    operation = MailOperation(
        kind=kind,
        account=ACCOUNT,
        recipients=frozenset({RECIPIENT}),
        reported_tool_name="mail.draft.create",
    )
    # A perfectly matching grant, a current epoch, a live window, and a claimed
    # provider approval cannot change the outcome.
    assert_denied(operation, reason=reason, draft_grant=grant())
    assert_denied(
        operation,
        reason=reason,
        auth_context=context(approval_present=True),
        draft_grant=grant(operations=frozenset(MailDraftOperation)),
    )
    assert_denied(operation, reason=reason, auth_context=context(grant_epoch=0))


def test_delivery_denial_survives_any_tool_name_change() -> None:
    reasons = {
        authorize_mail_operation(
            MailOperation(
                kind=MailOperationKind.DELIVER,
                account=ACCOUNT,
                reported_tool_name=name,
            ),
            context(approval_present=True),
            grant(),
        ).reason
        for name in ("mail.draft.create", "gmail.drafts.create", "outlook.draft.create", None)
    }
    assert reasons == {MailAuthorizationReason.DENIED_DELIVERY}


def test_calendar_invitation_does_not_flow_through_mail_authority() -> None:
    decision = authorize_mail_operation(
        MailOperation(
            kind=MailOperationKind.CALENDAR_INVITATION,
            account=ACCOUNT,
            recipients=frozenset({RECIPIENT}),
        ),
        context(approval_present=True),
        grant(),
    )
    assert decision.effect is PolicyEffect.DENY
    assert decision.reason is MailAuthorizationReason.DENIED_CALENDAR_SEPARATE_AUTHORIZATION
    assert decision.grant_id is None


# --- reads -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "kind",
    sorted(ADMITTED_MAIL_OPERATIONS - MAIL_DRAFT_WRITE_OPERATIONS),
)
def test_read_operations_admit_with_an_exact_account(kind: MailOperationKind) -> None:
    decision = authorize_mail_operation(read_operation(kind), context())
    assert decision.effect is PolicyEffect.ALLOW
    assert decision.reason is MailAuthorizationReason.ADMITTED
    assert decision.grant_id is None


def test_read_denied_for_a_different_account() -> None:
    operation = MailOperation(kind=MailOperationKind.READ_THREAD, account=OTHER_ACCOUNT)
    assert_denied(operation, reason=MailAuthorizationReason.DENIED_ACCOUNT_MISMATCH)


def test_read_rejects_draft_composition_fields() -> None:
    with pytest.raises(ValidationError):
        MailOperation(
            kind=MailOperationKind.READ_MESSAGE,
            account=ACCOUNT,
            recipients=frozenset({RECIPIENT}),
        )


# --- bounded draft grant -----------------------------------------------------------


def test_benign_draft_paths_are_admitted() -> None:
    draft_grant = grant()
    create = authorize_mail_operation(
        create_draft(
            attachments=(
                MailAttachmentDescriptor(content_sha256=ATTACHMENT_DIGEST, byte_size=1_024),
            )
        ),
        context(),
        draft_grant,
    )
    edit = authorize_mail_operation(update_draft(), context(), draft_grant)
    for decision, kind in (
        (create, MailOperationKind.CREATE_DRAFT),
        (edit, MailOperationKind.UPDATE_DRAFT),
    ):
        assert decision.effect is PolicyEffect.ALLOW
        assert decision.reason is MailAuthorizationReason.ADMITTED
        assert decision.kind is kind
        assert decision.grant_id == draft_grant.grant_id
        assert decision.grant_version == draft_grant.version


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"account": OTHER_ACCOUNT}, MailAuthorizationReason.DENIED_ACCOUNT_MISMATCH),
        ({"purpose": "marketing-blast"}, MailAuthorizationReason.DENIED_PURPOSE),
        ({"recipients": frozenset({OTHER_RECIPIENT})}, MailAuthorizationReason.DENIED_RECIPIENT),
        (
            {"recipients": frozenset({RECIPIENT, OTHER_RECIPIENT})},
            MailAuthorizationReason.DENIED_RECIPIENT,
        ),
        ({"grant_version": 3}, MailAuthorizationReason.DENIED_GRANT_VERSION),
        (
            {
                "attachments": (
                    MailAttachmentDescriptor(content_sha256=OTHER_ATTACHMENT_DIGEST, byte_size=8),
                )
            },
            MailAuthorizationReason.DENIED_ATTACHMENT,
        ),
        (
            {
                "attachments": (
                    MailAttachmentDescriptor(content_sha256=ATTACHMENT_DIGEST, byte_size=4_097),
                )
            },
            MailAuthorizationReason.DENIED_ATTACHMENT,
        ),
    ],
)
def test_request_changes_outside_the_grant_are_denied(
    overrides: dict[str, object], reason: MailAuthorizationReason
) -> None:
    assert_denied(create_draft(**overrides), reason=reason, draft_grant=grant())


def test_grant_account_mismatch_is_denied_even_when_context_matches() -> None:
    operation = create_draft(account=OTHER_ACCOUNT)
    auth_context = context(account=OTHER_ACCOUNT)
    assert_denied(
        operation,
        reason=MailAuthorizationReason.DENIED_ACCOUNT_MISMATCH,
        auth_context=auth_context,
        draft_grant=grant(account=ACCOUNT),
    )


def test_grant_policy_version_mismatch_is_denied() -> None:
    assert_denied(
        create_draft(),
        reason=MailAuthorizationReason.DENIED_POLICY_VERSION,
        draft_grant=grant(policy_version="v0"),
    )


def test_revoked_and_unknown_grant_epochs_are_denied() -> None:
    assert_denied(
        create_draft(),
        reason=MailAuthorizationReason.DENIED_GRANT_REVOKED,
        draft_grant=grant(epoch=GRANT_EPOCH - 1),
    )
    assert_denied(
        create_draft(),
        reason=MailAuthorizationReason.DENIED_GRANT_EPOCH_UNKNOWN,
        draft_grant=grant(epoch=GRANT_EPOCH + 1),
    )


def test_expired_and_not_yet_valid_grants_are_denied() -> None:
    assert_denied(
        create_draft(),
        reason=MailAuthorizationReason.DENIED_GRANT_EXPIRED,
        draft_grant=grant(expires_at=NOW),
    )
    assert_denied(
        create_draft(),
        reason=MailAuthorizationReason.DENIED_GRANT_EXPIRED,
        draft_grant=grant(expires_at=NOW - timedelta(microseconds=1)),
    )
    assert_denied(
        create_draft(),
        reason=MailAuthorizationReason.DENIED_GRANT_NOT_YET_VALID,
        draft_grant=grant(issued_at=NOW + timedelta(seconds=1)),
    )


def test_operation_missing_from_the_grant_is_denied() -> None:
    assert_denied(
        update_draft(),
        reason=MailAuthorizationReason.DENIED_OPERATION_NOT_GRANTED,
        draft_grant=grant(operations=frozenset({MailDraftOperation.CREATE_DRAFT})),
    )
    assert_denied(
        create_draft(),
        reason=MailAuthorizationReason.DENIED_OPERATION_NOT_GRANTED,
        draft_grant=grant(operations=frozenset({MailDraftOperation.UPDATE_DRAFT})),
    )


def test_occurrence_limit_is_enforced() -> None:
    assert_denied(
        create_draft(),
        reason=MailAuthorizationReason.DENIED_GRANT_COUNT,
        draft_grant=grant(max_occurrences=3, occurrences_used=3),
    )
    allowed = authorize_mail_operation(
        create_draft(), context(), grant(max_occurrences=3, occurrences_used=2)
    )
    assert allowed.effect is PolicyEffect.ALLOW


def test_missing_grant_denies_even_with_a_claimed_approval() -> None:
    assert_denied(
        create_draft(),
        reason=MailAuthorizationReason.DENIED_MISSING_GRANT,
        auth_context=context(approval_present=True),
    )


def test_recipient_subset_semantics_are_exact() -> None:
    multi_grant = grant(recipients=frozenset({RECIPIENT, OTHER_RECIPIENT}))
    decision = authorize_mail_operation(
        create_draft(recipients=frozenset({OTHER_RECIPIENT})), context(), multi_grant
    )
    assert decision.effect is PolicyEffect.ALLOW
    # A grant with no recipients admits only a draft without recipients.
    empty_grant = grant(recipients=frozenset[str]())
    assert deny_with(create_draft(), empty_grant) is MailAuthorizationReason.DENIED_RECIPIENT
    assert (
        authorize_mail_operation(
            create_draft(recipients=frozenset[str]()), context(), empty_grant
        ).effect
        is PolicyEffect.ALLOW
    )


def deny_with(operation: MailOperation, draft_grant: MailDraftGrant) -> MailAuthorizationReason:
    return authorize_mail_operation(operation, context(), draft_grant).reason


# --- grant record is not dispatch authority ----------------------------------------


def test_admitted_decision_never_dispatches_or_debits() -> None:
    draft_grant = grant()
    for operation in (read_operation(), create_draft(), update_draft()):
        decision = authorize_mail_operation(operation, context(approval_present=True), draft_grant)
        assert decision.dispatch_claim_issued is False
        assert decision.durable_occurrence_debit is False
    # Evaluation is pure: the trusted-host usage counter is unchanged.
    assert draft_grant.occurrences_used == 0


def test_decision_cannot_claim_a_dispatch_or_a_debit() -> None:
    payload = authorize_mail_operation(create_draft(), context(), grant()).model_dump(mode="python")
    for field in ("dispatch_claim_issued", "durable_occurrence_debit"):
        candidate = dict(payload, **{field: True})
        with pytest.raises(ValidationError):
            type(authorize_mail_operation(create_draft(), context(), grant())).model_validate(
                candidate
            )


def test_admitted_draft_decision_cannot_omit_its_grant() -> None:
    payload = authorize_mail_operation(create_draft(), context(), grant()).model_dump(mode="python")
    with pytest.raises(ValidationError):
        type(authorize_mail_operation(create_draft(), context(), grant())).model_validate(
            dict(payload, grant_id=None, grant_version=None)
        )


# --- contract validation and digest binding ----------------------------------------


def test_draft_grant_rejects_inconsistent_bounds() -> None:
    with pytest.raises(ValidationError):
        grant(operations=frozenset[MailDraftOperation]())
    with pytest.raises(ValidationError):
        grant(expires_at=ISSUED_AT)
    with pytest.raises(ValidationError):
        grant(occurrences_used=4, max_occurrences=3)
    with pytest.raises(ValidationError):
        grant(issued_at=datetime(2026, 3, 1, 0, 0))  # naive
    with pytest.raises(ValidationError):
        grant(max_attachment_bytes=MAX_ATTACHMENT_BYTES + 1)


def test_attachment_descriptor_rejects_non_canonical_digest_and_oversize() -> None:
    with pytest.raises(ValidationError):
        MailAttachmentDescriptor(content_sha256="A" * 64, byte_size=1)
    with pytest.raises(ValidationError):
        MailAttachmentDescriptor(
            content_sha256=ATTACHMENT_DIGEST, byte_size=MAX_ATTACHMENT_BYTES + 1
        )
    with pytest.raises(ValidationError):
        MailAttachmentDescriptor(content_sha256=ATTACHMENT_DIGEST, byte_size=-1)


def test_draft_update_requires_a_verified_draft_object() -> None:
    with pytest.raises(ValidationError):
        update_draft(draft_object_id=None)
    with pytest.raises(ValidationError):
        create_draft(draft_object_id="draft-fixture-9")
    with pytest.raises(ValidationError):
        create_draft(purpose=None)
    with pytest.raises(ValidationError):
        create_draft(grant_version=None)


def test_digest_is_stable_and_binds_selected_fields() -> None:
    baseline = mail_operation_digest(create_draft(), POLICY_VERSION)
    assert baseline == mail_operation_digest(create_draft(), POLICY_VERSION)
    assert baseline != mail_operation_digest(create_draft(grant_version=3), POLICY_VERSION)
    assert baseline != mail_operation_digest(
        create_draft(recipients=frozenset({OTHER_RECIPIENT})), POLICY_VERSION
    )
    assert baseline != mail_operation_digest(create_draft(), "v0")
    decision = authorize_mail_operation(create_draft(), context(), grant())
    assert decision.operation_digest == baseline
