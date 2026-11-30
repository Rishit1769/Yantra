"""Explicit billable validation uses the configured account's attempt limits."""

from collections.abc import Iterator
from contextlib import contextmanager

from pydantic import SecretStr

from yantra.core.contracts import TokenUsage
from yantra.providers.attempt_budget import AttemptBudgetConfig, ProviderAttemptBudget
from yantra.providers.attempt_gate import (
    AttemptGateConfig,
    ProviderAttemptGate,
    ProviderEndpointKey,
)
from yantra.providers.base import ModelRequest, ModelResponse
from yantra.providers.gateway import ModelGateway
from yantra.providers.mock import MockProvider
from yantra.providers.registry import ProviderRegistry
from yantra.providers.validation import CredentialValidationResult, CredentialValidationStatus
from yantra.security.credentials import CredentialManager


class SmokeAdapter(MockProvider):
    credential_reference = "env://SYNTHETIC_SMOKE_DEFAULT"

    def __init__(self) -> None:
        super().__init__(provider_id="smoke")
        self.calls = 0

    async def validate_credentials(self, secret: SecretStr | None) -> CredentialValidationResult:
        return CredentialValidationResult(
            provider_id=self.provider_id,
            status=CredentialValidationStatus.UNVERIFIED,
            message="fixture can verify only through inference",
        )

    @contextmanager
    def use_credential(self, secret: SecretStr) -> Iterator[None]:
        assert secret.get_secret_value() == "synthetic-account"
        yield

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.calls += 1
        return self.text_response(
            request,
            "OK",
            provider_id=self.provider_id,
            usage=TokenUsage(input_tokens=3, output_tokens=1, total_tokens=4),
        )


def configured(
    *, token_limit: int
) -> tuple[ModelGateway, SmokeAdapter, ProviderAttemptGate, ProviderAttemptBudget]:
    adapter = SmokeAdapter()
    registry = ProviderRegistry()
    registry.register(adapter)
    gate = ProviderAttemptGate(AttemptGateConfig(global_capacity=1, per_key_capacity=1))
    budget = ProviderAttemptBudget(AttemptBudgetConfig(global_token_limit=token_limit))
    credentials = CredentialManager(
        environment={
            "SYNTHETIC_SMOKE_DEFAULT": "synthetic-account",
            "SYNTHETIC_SMOKE_OTHER": "synthetic-other-account",
        }
    )
    gateway = ModelGateway(
        registry,
        credential_manager=credentials,
        attempt_gate=gate,
        attempt_budget=budget,
        attempt_keys={"smoke": ProviderEndpointKey("smoke", "test-endpoint", "configured-account")},
    )
    return gateway, adapter, gate, budget


async def test_billable_smoke_records_normal_attempt_usage() -> None:
    gateway, adapter, gate, budget = configured(token_limit=16)

    result = await gateway.validate_credentials(
        "smoke", smoke_test_model="smoke/model-a", allow_billable_smoke_test=True
    )

    assert result.status is CredentialValidationStatus.VALID
    assert adapter.calls == 1
    assert (await gate.snapshot()).attempts_started_total == 1
    assert (await budget.snapshot()).observed_tokens == 4


async def test_billable_smoke_respects_strict_budget_and_account_binding() -> None:
    gateway, adapter, gate, budget = configured(token_limit=15)
    result = await gateway.validate_credentials(
        "smoke", smoke_test_model="smoke/model-a", allow_billable_smoke_test=True
    )
    assert result.status is CredentialValidationStatus.UNVERIFIED
    assert "admission" in result.message

    result = await gateway.validate_credentials(
        "smoke",
        credential_reference="env://SYNTHETIC_SMOKE_OTHER",
        smoke_test_model="smoke/model-a",
        allow_billable_smoke_test=True,
    )

    assert result.status is CredentialValidationStatus.UNVERIFIED
    assert "configured account" in result.message
    assert adapter.calls == 0
    assert (await gate.snapshot()).in_flight == 0
    assert (await budget.snapshot()).in_flight == 0
