"""Tests for the shared normalized mail draft contract (spec §18.2)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from yantra.integrations.mail.drafts import (
    MAX_BODY_BYTES,
    MAX_RECIPIENTS,
    MAX_SUBJECT_LENGTH,
    DraftContractError,
    DraftKind,
    DraftState,
    MailDraftInput,
    MailDraftResult,
    local_content_ref,
    validate_address,
    validate_resource_id,
)


def make_draft(**overrides: object) -> MailDraftInput:
    payload: dict[str, object] = {
        "account_id": "acct-1",
        "kind": DraftKind.NEW,
        "to": ["user@example.com"],
        "subject": "Quarterly update",
        "text": "Hello",
        "disclosure_policy": "local_only",
    }
    payload.update(overrides)
    return MailDraftInput.model_validate(payload)


def test_draft_state_has_no_sent_or_delivered_state() -> None:
    values = {state.value for state in DraftState}
    assert values == {
        "LOCAL_ONLY",
        "SAVED",
        "UPDATED",
        "CONFLICT",
        "UNSUPPORTED",
        "DENIED",
        "FAILED",
        "UNKNOWN",
    }
    assert "SENT" not in values
    assert "DELIVERED" not in values
    assert set(MailDraftInput.model_fields) == {
        "account_id",
        "kind",
        "to",
        "cc",
        "bcc",
        "subject",
        "text",
        "html",
        "source_message_id",
        "draft_id",
        "expected_version",
        "attachment_refs",
        "disclosure_policy",
    }
    assert set(MailDraftResult.model_fields) == {
        "effect_id",
        "attempt_id",
        "state",
        "provider_draft_id",
        "thread_id",
        "view_url",
        "content_ref",
        "receipt",
    }


def test_new_draft_accepts_bounded_input_and_freezes() -> None:
    draft = make_draft(
        cc=["Copy@Example.com"],
        bcc=["blind@example.com"],
        html="<p>Hello</p>",
    )
    assert draft.kind is DraftKind.NEW
    with pytest.raises(ValidationError):
        draft.subject = "changed"  # type: ignore[misc]


@pytest.mark.parametrize(
    "bad_address",
    [
        "User <user@example.com>",
        "user@example.com, other@example.com",
        "user@example.com\r\nBcc: evil@example.com",
        "user@example.com\nBcc: evil@example.com",
        "no-at-sign.example.com",
        "user@@example.com",
        "user@localhost",
        "user@-bad.example.com",
        ".leading@example.com",
        "trailing.@example.com",
        "user name@example.com",
        "",
    ],
)
def test_address_parser_rejects_malformed_or_injected_addresses(bad_address: str) -> None:
    with pytest.raises((DraftContractError, ValidationError)):
        validate_address(bad_address)
    with pytest.raises(ValidationError):
        make_draft(to=[bad_address])


def test_address_parser_accepts_bare_addresses() -> None:
    assert validate_address("first.last+tag@sub.example.com") == "first.last+tag@sub.example.com"


@pytest.mark.parametrize("field", ["subject", "to"])
def test_crlf_rejected_in_headers(field: str) -> None:
    if field == "subject":
        with pytest.raises(ValidationError):
            make_draft(subject="Hello\r\nBcc: evil@example.com")
    else:
        with pytest.raises(ValidationError):
            make_draft(to=["user@example.com\r\nBcc: evil@example.com"])


def test_recipient_count_subject_and_body_bounds() -> None:
    too_many = [f"user{index}@example.com" for index in range(MAX_RECIPIENTS + 1)]
    with pytest.raises(ValidationError):
        make_draft(to=too_many)
    with pytest.raises(ValidationError):
        make_draft(subject="x" * (MAX_SUBJECT_LENGTH + 1))
    with pytest.raises(ValidationError):
        make_draft(text="x" * (MAX_BODY_BYTES + 1))
    with pytest.raises(ValidationError):
        make_draft(html="x" * (MAX_BODY_BYTES + 1))
    # Exactly at the limits is allowed.
    draft = make_draft(subject="x" * MAX_SUBJECT_LENGTH, text="x" * MAX_BODY_BYTES)
    assert len(draft.subject) == MAX_SUBJECT_LENGTH


@pytest.mark.parametrize("kind", [DraftKind.REPLY, DraftKind.FORWARD])
def test_reply_and_forward_require_source_message_id(kind: DraftKind) -> None:
    with pytest.raises(ValidationError):
        make_draft(kind=kind)
    draft = make_draft(kind=kind, source_message_id="AAMkAGI2-EXAMPLE_1=3")
    assert draft.source_message_id == "AAMkAGI2-EXAMPLE_1=3"


def test_resource_id_rejects_path_traversal_and_injection() -> None:
    for bad in ["../other", "id/../x", "id?x=1", "id#frag", "id with space", "id\nX", "", ".."]:
        with pytest.raises((DraftContractError, ValidationError)):
            validate_resource_id(bad)
    assert validate_resource_id("AAMkAGI2-EXAMPLE_1=3") == "AAMkAGI2-EXAMPLE_1=3"


def test_local_content_ref_is_deterministic_and_input_sensitive() -> None:
    draft = make_draft()
    same = make_draft()
    other = make_draft(subject="Other subject")
    assert local_content_ref(draft) == local_content_ref(same)
    assert local_content_ref(draft) != local_content_ref(other)
    assert local_content_ref(draft).startswith("local-draft:")


def test_no_reply_all_kind_exists() -> None:
    assert {kind.value for kind in DraftKind} == {"NEW", "REPLY", "FORWARD"}
    with pytest.raises(ValidationError):
        make_draft(kind="REPLY_ALL")
