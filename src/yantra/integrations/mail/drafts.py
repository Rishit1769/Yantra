"""Shared normalized mail draft contract for provider mail connectors.

Implements the ``MailDraftInput`` / ``MailDraftResult`` / ``DraftState``
contract of dream_build.md §18.2, reused by the Gmail and Outlook connectors.
There is deliberately no SENT or DELIVERED state and no delivery operation:
YANTRA prepares drafts only and the user manually reviews and sends them in
the provider UI.

Validation here is strict and bounded: addresses use a narrow parser, CR/LF
header injection is rejected in headers and identifiers, recipient count,
subject length and body bytes are bounded, and REPLY/FORWARD require an exact
source message id. No reply-all inference is performed.
"""

from __future__ import annotations

import hashlib
import json
import re
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

MAX_RECIPIENTS = 100
MAX_SUBJECT_LENGTH = 998
MAX_BODY_BYTES = 1_000_000
MAX_ADDRESS_LENGTH = 254
MAX_RESOURCE_ID_LENGTH = 512
MAX_ATTACHMENT_REFS = 20
MAX_POLICY_LENGTH = 256
MAX_ACCOUNT_ID_LENGTH = 256

_HARD_FORBIDDEN = ("\r", "\n", "\x00")

_LOCAL_PART_PATTERN = re.compile(
    r"^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*$"
)
_DOMAIN_LABEL_PATTERN = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?$")
_RESOURCE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._=+-]{1,512}$")
_CONTROL_PATTERN = re.compile(r"[\x00-\x1f\x7f]")


class DraftContractError(ValueError):
    """Raised when a normalized draft input violates the bounded contract."""


class DraftKind(StrEnum):
    """Only new, reply and forward drafts exist; no reply-all inference."""

    NEW = "NEW"
    REPLY = "REPLY"
    FORWARD = "FORWARD"


class DraftState(StrEnum):
    """Normalized draft state. Deliberately has no SENT or DELIVERED state."""

    LOCAL_ONLY = "LOCAL_ONLY"
    SAVED = "SAVED"
    UPDATED = "UPDATED"
    CONFLICT = "CONFLICT"
    UNSUPPORTED = "UNSUPPORTED"
    DENIED = "DENIED"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"


def _has_forbidden(value: str) -> bool:
    return any(marker in value for marker in _HARD_FORBIDDEN)


def validate_resource_id(value: str, *, label: str = "resource id") -> str:
    """Validate a bounded provider resource id before URL interpolation."""

    if (
        not value
        or len(value) > MAX_RESOURCE_ID_LENGTH
        or value in {".", ".."}
        or not _RESOURCE_ID_PATTERN.fullmatch(value)
    ):
        raise DraftContractError(f"{label} is not a bounded safe identifier")
    return value


def validate_address(value: str) -> str:
    """Validate a single bare email address with a strict bounded parser."""

    if not value or len(value) > MAX_ADDRESS_LENGTH:
        raise DraftContractError("address must be non-empty and bounded")
    if _has_forbidden(value) or _CONTROL_PATTERN.search(value) or any(c.isspace() for c in value):
        raise DraftContractError("address contains whitespace or control characters")
    if any(character in value for character in '<>(),;:"[]\\'):
        raise DraftContractError(
            "address must be a bare address without display name or delimiters"
        )
    if value.count("@") != 1:
        raise DraftContractError("address must contain exactly one @")
    local, domain = value.split("@", 1)
    if not local or len(local) > 64 or not _LOCAL_PART_PATTERN.fullmatch(local):
        raise DraftContractError("address local part is invalid")
    labels = domain.split(".")
    if len(labels) < 2 or any(not _DOMAIN_LABEL_PATTERN.fullmatch(label) for label in labels):
        raise DraftContractError("address domain is invalid")
    return value


def _validate_header_text(value: str, *, label: str, allow_empty: bool = False) -> str:
    if _has_forbidden(value):
        raise DraftContractError(f"{label} must not contain CR, LF or NUL")
    if not allow_empty and not value:
        raise DraftContractError(f"{label} must not be empty")
    return value


def _validate_body(value: str | None, *, label: str) -> str | None:
    if value is None:
        return None
    if "\x00" in value:
        raise DraftContractError(f"{label} must not contain NUL")
    if len(value.encode("utf-8")) > MAX_BODY_BYTES:
        raise DraftContractError(f"{label} exceeds the bounded body size")
    return value


def _validate_address_list(value: tuple[str, ...], *, label: str) -> tuple[str, ...]:
    if len(value) > MAX_RECIPIENTS:
        raise DraftContractError(f"{label} exceeds {MAX_RECIPIENTS} recipients")
    for address in value:
        validate_address(address)
    return value


class MailDraftInput(BaseModel):
    """Normalized, bounded draft input shared by mail connectors (§18.2)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    account_id: str
    kind: DraftKind
    to: tuple[str, ...] = ()
    cc: tuple[str, ...] = ()
    bcc: tuple[str, ...] = ()
    subject: str
    text: str | None = None
    html: str | None = None
    source_message_id: str | None = None
    draft_id: str | None = None
    expected_version: str | None = None
    attachment_refs: tuple[str, ...] = ()
    disclosure_policy: str

    @field_validator("account_id")
    @classmethod
    def _check_account_id(cls, value: str) -> str:
        _validate_header_text(value, label="account_id")
        if len(value) > MAX_ACCOUNT_ID_LENGTH:
            raise DraftContractError("account_id is too long")
        return value

    @field_validator("subject")
    @classmethod
    def _check_subject(cls, value: str) -> str:
        _validate_header_text(value, label="subject", allow_empty=True)
        if len(value) > MAX_SUBJECT_LENGTH:
            raise DraftContractError(f"subject exceeds {MAX_SUBJECT_LENGTH} characters")
        return value

    @field_validator("text")
    @classmethod
    def _check_text(cls, value: str | None) -> str | None:
        return _validate_body(value, label="text")

    @field_validator("html")
    @classmethod
    def _check_html(cls, value: str | None) -> str | None:
        return _validate_body(value, label="html")

    @field_validator("source_message_id", "draft_id")
    @classmethod
    def _check_optional_id(cls, value: str | None, info: Any) -> str | None:
        if value is None:
            return None
        label = str(getattr(info, "field_name", "identifier"))
        return validate_resource_id(value, label=label)

    @field_validator("expected_version")
    @classmethod
    def _check_expected_version(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _validate_header_text(value, label="expected_version")
        if len(value) > MAX_RESOURCE_ID_LENGTH or _CONTROL_PATTERN.search(value):
            raise DraftContractError("expected_version is not bounded")
        return value

    @field_validator("attachment_refs")
    @classmethod
    def _check_attachment_refs(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if len(value) > MAX_ATTACHMENT_REFS:
            raise DraftContractError("too many attachment references")
        for ref in value:
            _validate_header_text(ref, label="attachment_ref")
            if len(ref) > MAX_RESOURCE_ID_LENGTH:
                raise DraftContractError("attachment reference is too long")
        return value

    @field_validator("disclosure_policy")
    @classmethod
    def _check_disclosure_policy(cls, value: str) -> str:
        _validate_header_text(value, label="disclosure_policy")
        if len(value) > MAX_POLICY_LENGTH:
            raise DraftContractError("disclosure_policy is too long")
        return value

    @model_validator(mode="after")
    def _check_contract(self) -> MailDraftInput:
        _validate_address_list(self.to, label="to")
        _validate_address_list(self.cc, label="cc")
        _validate_address_list(self.bcc, label="bcc")
        if len(self.to) + len(self.cc) + len(self.bcc) > MAX_RECIPIENTS:
            raise DraftContractError(f"total recipients exceed {MAX_RECIPIENTS}")
        if self.kind in {DraftKind.REPLY, DraftKind.FORWARD} and not self.source_message_id:
            raise DraftContractError("REPLY and FORWARD drafts require source_message_id")
        return self


class MailDraftResult(BaseModel):
    """Normalized draft execution result shared by mail connectors (§18.2)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    effect_id: str | None = None
    attempt_id: str | None = None
    state: DraftState
    provider_draft_id: str | None = None
    thread_id: str | None = None
    view_url: str | None = None
    content_ref: str | None = None
    receipt: str | None = None


def local_content_ref(draft: MailDraftInput) -> str:
    """Return a deterministic local content reference for manual copying."""

    encoded = json.dumps(
        draft.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    return f"local-draft:{hashlib.sha256(encoded).hexdigest()}"


def normalized_recipients(addresses: tuple[str, ...]) -> tuple[str, ...]:
    """Normalize an address tuple for exact recipient comparison."""

    return tuple(address.strip().lower() for address in addresses)


__all__ = [
    "MAX_ADDRESS_LENGTH",
    "MAX_ATTACHMENT_REFS",
    "MAX_BODY_BYTES",
    "MAX_RECIPIENTS",
    "MAX_RESOURCE_ID_LENGTH",
    "MAX_SUBJECT_LENGTH",
    "DraftContractError",
    "DraftKind",
    "DraftState",
    "MailDraftInput",
    "MailDraftResult",
    "local_content_ref",
    "normalized_recipients",
    "validate_address",
    "validate_resource_id",
]
