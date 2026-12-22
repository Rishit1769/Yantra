"""Focused tests for provider data-processing policy and scope gates (spec 17.2/17.7)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from yantra.core.errors import YantraError
from yantra.integrations.accounts.policy import (
    ProviderDataPolicy,
    ScopePolicyError,
)


@pytest.fixture
def policy() -> ProviderDataPolicy:
    return ProviderDataPolicy()


@pytest.mark.parametrize(
    "purpose",
    ["persistent_memory", "adaptation", "training", "evaluation_dataset", "distillation"],
)
@pytest.mark.parametrize("data_class", ["mail", "calendar"])
@pytest.mark.parametrize("destination", ["local", "cloud_model"])
def test_google_workspace_purposes_denied_even_with_consent(
    policy: ProviderDataPolicy,
    purpose: str,
    data_class: str,
    destination: str,
) -> None:
    decision = policy.check(
        "google",
        data_class,
        purpose,
        destination,
        disclosure_consent=True,
    )
    assert decision.allowed is False
    assert decision.reason == "provider_policy_denied"


def test_google_transient_task_context_allowed_locally(policy: ProviderDataPolicy) -> None:
    decision = policy.check("google", "mail", "transient_task_context", "local")
    assert decision.allowed is True
    assert decision.reason == "allowed"


def test_cloud_model_destination_requires_disclosure_consent(policy: ProviderDataPolicy) -> None:
    denied = policy.check("google", "mail", "transient_task_context", "cloud_model")
    assert denied.allowed is False
    assert denied.reason == "disclosure_consent_required"
    assert denied.requires_disclosure_consent is True

    allowed = policy.check(
        "google",
        "mail",
        "transient_task_context",
        "cloud_model",
        disclosure_consent=True,
    )
    assert allowed.allowed is True
    assert allowed.reason == "allowed_with_disclosure_consent"
    assert allowed.requires_disclosure_consent is False


def test_google_technical_info_retention_is_thirty_days(policy: ProviderDataPolicy) -> None:
    assert policy.max_retention("google", "technical_info") == timedelta(days=30)
    assert policy.max_retention("google", "mail") == timedelta(0)
    assert policy.max_retention("microsoft", "mail") is None

    decision = policy.check(
        "google",
        "technical_info",
        "transient_task_context",
        "local",
    )
    assert decision.allowed is True
    assert decision.max_retention == timedelta(days=30)


def test_microsoft_policy_and_unknown_inputs(policy: ProviderDataPolicy) -> None:
    allowed = policy.check("microsoft", "mail", "persistent_memory", "local")
    assert allowed.allowed is True

    denied = policy.check(
        "microsoft",
        "mail",
        "training",
        "local",
        disclosure_consent=True,
    )
    assert denied.allowed is False

    consent_required = policy.check("microsoft", "mail", "transient_task_context", "remote_model")
    assert consent_required.allowed is False
    assert consent_required.requires_disclosure_consent is True

    assert policy.check("unknown", "mail", "transient_task_context", "local").allowed is False
    assert policy.check("google", "", "transient_task_context", "local").allowed is False
    assert policy.check("google", "mail", "", "local").allowed is False
    assert policy.check("google", "mail", "transient_task_context", "").allowed is False
    assert policy.check("google", "unknown", "transient_task_context", "local").allowed is False


@pytest.mark.parametrize(
    ("provider", "scope"),
    [
        ("microsoft", "Mail.Send"),
        ("microsoft", "mail.send"),
        ("microsoft", "https://graph.microsoft.com/Mail.Send"),
        ("microsoft", "Mail.Send.Shared"),
        ("google", "gmail.send"),
        ("google", "https://www.googleapis.com/auth/gmail.send"),
        ("google", "https://mail.google.com/"),
        ("google", "https://www.googleapis.com/auth/gmail.modify"),
    ],
)
def test_send_capable_scopes_are_refused(
    policy: ProviderDataPolicy, provider: str, scope: str
) -> None:
    with pytest.raises(ScopePolicyError) as refused:
        policy.validate_requested_scopes(provider, ["openid", scope])
    assert isinstance(refused.value, YantraError)
    assert scope not in str(refused.value)


def test_safe_scopes_are_accepted_and_deduplicated(policy: ProviderDataPolicy) -> None:
    google_scopes = [
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.compose",
        "https://www.googleapis.com/auth/gmail.readonly",
    ]
    assert policy.validate_requested_scopes("google", google_scopes) == (
        "https://www.googleapis.com/auth/gmail.readonly",
        "https://www.googleapis.com/auth/gmail.compose",
    )
    assert policy.validate_requested_scopes("microsoft", ["Mail.Read", "Calendars.ReadWrite"]) == (
        "Mail.Read",
        "Calendars.ReadWrite",
    )


def test_malformed_or_empty_scope_requests_are_refused(policy: ProviderDataPolicy) -> None:
    with pytest.raises(ScopePolicyError):
        policy.validate_requested_scopes("google", [])
    with pytest.raises(ScopePolicyError):
        policy.validate_requested_scopes("google", "gmail.readonly")
    with pytest.raises(ScopePolicyError):
        policy.validate_requested_scopes("google", ["has space"])
    with pytest.raises(ScopePolicyError):
        policy.validate_requested_scopes("unknown", ["Mail.Read"])
