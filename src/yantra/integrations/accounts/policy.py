"""Provider data-processing policy and scope gates for connectors.

Implements the Google Workspace agentic-use restrictions, disclosure consent
boundary for remote/cloud model destinations and send-capability scope refusal
from approved spec sections 17.2 and 17.7.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta

from yantra.core.errors import YantraError

_SUPPORTED_PROVIDERS = frozenset({"google", "microsoft"})
_GOOGLE_DATA_CLASSES = frozenset({"mail", "calendar", "technical_info"})
_MICROSOFT_DATA_CLASSES = frozenset({"mail", "calendar", "technical_info"})
_GOOGLE_ALLOWED_PURPOSES = frozenset({"transient_task_context"})
_GOOGLE_DENIED_PURPOSES = frozenset(
    {
        "persistent_memory",
        "adaptation",
        "training",
        "evaluation_dataset",
        "distillation",
    }
)
_GLOBALLY_PROHIBITED_PURPOSES = frozenset({"training", "evaluation_dataset", "distillation"})
_MICROSOFT_ALLOWED_PURPOSES = frozenset({"transient_task_context", "persistent_memory"})
_GOOGLE_SEND_CAPABLE_TOKENS = frozenset({"gmail.send", "gmail.modify"})
_GOOGLE_FULL_MAILBOX_SCOPES = frozenset({"https://mail.google.com/", "https://mail.google.com"})
_TECHNICAL_INFO_RETENTION = timedelta(days=30)
_MAX_SCOPE_LENGTH = 512


class ConnectorPolicyError(YantraError):
    """Base class for connector data-policy and scope-gate failures."""

    code = "connector_policy_error"


class ScopePolicyError(ConnectorPolicyError):
    """Requested scopes include a prohibited send capability or malformed scope."""

    code = "connector_scope_prohibited"

    def __init__(self) -> None:
        super().__init__("Requested connector scopes violate the provider connector policy.")


@dataclass(frozen=True, slots=True)
class PolicyDecision:
    """Explicit allow or deny for one connector data-processing combination."""

    allowed: bool
    reason: str
    requires_disclosure_consent: bool = False
    max_retention: timedelta | None = None


def _normalize(value: str) -> str:
    return value.strip().lower()


def _is_remote_destination(destination: str) -> bool:
    """Conservatively treat any non-local destination as remote/cloud."""

    if destination in {"local", "local_model", "local_only", "device", "on_device"}:
        return False
    return not (destination.startswith("local_") or destination.startswith("local-"))


def _token(scope: str) -> str:
    return scope.strip().lower().rsplit("/", 1)[-1]


def _is_prohibited_scope(provider: str, scope: str) -> bool:
    lowered = scope.strip().lower()
    token = _token(scope)
    if provider == "microsoft":
        return token == "mail.send" or token.startswith("mail.send.")
    if provider == "google":
        if lowered in _GOOGLE_FULL_MAILBOX_SCOPES:
            return True
        return token in _GOOGLE_SEND_CAPABLE_TOKENS or token.startswith("gmail.send.")
    return False


class ProviderDataPolicy:
    """Provider-specific classification, retention, destination and scope checks."""

    def check(
        self,
        provider: str,
        data_class: str,
        purpose: str,
        destination: str,
        *,
        disclosure_consent: bool = False,
    ) -> PolicyDecision:
        """Decide whether processing is permitted for the given combination.

        A remote/cloud model destination additionally requires
        ``disclosure_consent``; consent never overrides a provider-policy denial.
        """

        prov = _normalize(provider)
        cls = _normalize(data_class)
        purp = _normalize(purpose)
        dest = _normalize(destination)
        if not prov or not cls or not purp or not dest:
            return PolicyDecision(False, "invalid_request")
        if prov not in _SUPPORTED_PROVIDERS:
            return PolicyDecision(False, "unsupported_provider")

        retention = self.max_retention(prov, cls)
        if prov == "google":
            if cls not in _GOOGLE_DATA_CLASSES:
                return PolicyDecision(False, "unsupported_data_class")
            if purp in _GOOGLE_DENIED_PURPOSES:
                return PolicyDecision(
                    False,
                    "provider_policy_denied",
                    max_retention=retention,
                )
            if purp not in _GOOGLE_ALLOWED_PURPOSES:
                return PolicyDecision(False, "unsupported_purpose", max_retention=retention)
        else:
            if cls not in _MICROSOFT_DATA_CLASSES:
                return PolicyDecision(False, "unsupported_data_class")
            if purp in _GLOBALLY_PROHIBITED_PURPOSES:
                return PolicyDecision(
                    False,
                    "provider_policy_denied",
                    max_retention=retention,
                )
            if purp not in _MICROSOFT_ALLOWED_PURPOSES:
                return PolicyDecision(False, "unsupported_purpose", max_retention=retention)

        if _is_remote_destination(dest):
            if not disclosure_consent:
                return PolicyDecision(
                    False,
                    "disclosure_consent_required",
                    requires_disclosure_consent=True,
                    max_retention=retention,
                )
            return PolicyDecision(
                True,
                "allowed_with_disclosure_consent",
                max_retention=retention,
            )
        return PolicyDecision(True, "allowed", max_retention=retention)

    def max_retention(self, provider: str, data_class: str) -> timedelta | None:
        """Return the maximum documented retention, or None when unconstrained here.

        Google Technical Information is capped at 30 days. Google mail/calendar
        has no documented persistent-retention basis in this slice, represented
        as zero retention. Other combinations return None, meaning this local
        policy defines no ceiling; provider terms still apply.
        """

        prov = _normalize(provider)
        cls = _normalize(data_class)
        if prov == "google" and cls == "technical_info":
            return _TECHNICAL_INFO_RETENTION
        if prov == "google" and cls in {"mail", "calendar"}:
            return timedelta(0)
        return None

    def validate_requested_scopes(
        self, provider: str, scopes: Iterable[str] | str
    ) -> tuple[str, ...]:
        """Refuse send-capable or malformed scopes and return unique valid scopes."""

        prov = _normalize(provider)
        if prov not in _SUPPORTED_PROVIDERS:
            raise ScopePolicyError()
        if isinstance(scopes, str):
            raise ScopePolicyError()
        result: list[str] = []
        seen: set[str] = set()
        for scope in scopes:
            if (
                not scope.strip()
                or len(scope) > _MAX_SCOPE_LENGTH
                or any(character.isspace() for character in scope)
                or any(ord(character) < 32 for character in scope)
            ):
                raise ScopePolicyError()
            if _is_prohibited_scope(prov, scope):
                raise ScopePolicyError()
            if scope in seen:
                continue
            seen.add(scope)
            result.append(scope)
        if not result:
            raise ScopePolicyError()
        return tuple(result)
