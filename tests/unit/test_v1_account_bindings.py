"""Red-first tests for account binding lifecycle, token vault and refresh (v1 §17.5–17.6)."""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import SecretStr, ValidationError

from yantra.integrations.accounts import (
    AccountBinding,
    AccountConflictError,
    AccountError,
    AccountNotFoundError,
    AccountRegistry,
    AccountSelectionError,
    AccountStatus,
    ConnectorTool,
    InvalidAccountStateError,
    InvalidGrantError,
    KeyringTokenVault,
    RevocationResult,
    StoredToken,
    TokenRefresher,
    TokenRefreshError,
    TokenRefreshResult,
    TokenVaultError,
    WritePreviewAccount,
)
from yantra.security.credentials import CredentialManager

T0 = datetime(2026, 12, 22, 12, 0, tzinfo=UTC)
ACCESS_SECRET = "ya29.SUPER_SECRET_ACCESS_TOKEN_VALUE_12345"
REFRESH_SECRET = "1//SUPER_SECRET_REFRESH_TOKEN_VALUE_98765"
ROTATED_REFRESH_SECRET = "1//ROTATED_SECRET_REFRESH_TOKEN_VALUE_55555"


class FakeVault:
    def __init__(self) -> None:
        self.records: dict[str, StoredToken] = {}
        self.deleted: list[str] = []
        self.fail_store = False

    def load(self, reference: str) -> StoredToken | None:
        return self.records.get(reference)

    def store(self, reference: str, token: StoredToken) -> None:
        if self.fail_store:
            raise TokenVaultError("simulated vault write failure")
        self.records[reference] = token

    def delete(self, reference: str) -> None:
        self.deleted.append(reference)
        self.records.pop(reference, None)


class FakeEndpoint:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.delay = 0.0
        self.active = 0
        self.max_active = 0
        self.mode = "ok"

    async def refresh(
        self, binding_account_id: str, credential_ref: str, refresh_token: SecretStr
    ) -> TokenRefreshResult:
        self.calls.append((binding_account_id, credential_ref))
        self.active += 1
        self.max_active = max(self.max_active, self.active)
        try:
            if self.delay:
                await asyncio.sleep(self.delay)
            if self.mode == "invalid_grant":
                raise InvalidGrantError(reason="invalid_grant")
            if self.mode == "revoked":
                raise InvalidGrantError(reason="revoked")
            if self.mode == "boom":
                raise RuntimeError(f"endpoint exploded token={refresh_token.get_secret_value()}")
            rotated = (
                SecretStr(ROTATED_REFRESH_SECRET) if refresh_token.get_secret_value() else None
            )
            return TokenRefreshResult(
                access_token=SecretStr(ACCESS_SECRET),
                refresh_token=rotated,
                expires_at=T0 + timedelta(hours=1),
            )
        finally:
            self.active -= 1


class Revoker:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def revoke(self, binding: AccountBinding) -> RevocationResult:
        self.calls.append(binding.account_id)
        return RevocationResult(revoked=True)


def make_binding(
    account_id: str = "acct-1",
    *,
    owner_id: str = "owner-1",
    email: str = "user@example.com",
    subject: str = "sub-1",
    tenant_hint: str | None = "tenant-a",
    status: AccountStatus = AccountStatus.CONNECTING,
    local_tool_grants: tuple[str, ...] = ("mail.draft.create",),
) -> AccountBinding:
    return AccountBinding(
        account_id=account_id,
        owner_id=owner_id,
        provider="google",
        issuer="https://accounts.google.com",
        subject=subject,
        tenant_hint=tenant_hint,
        display_email=email,
        alias=f"Alias {account_id}",
        granted_scopes=("https://www.googleapis.com/auth/gmail.readonly",),
        local_tool_grants=local_tool_grants,
        credential_ref=f"keyring://yantra-accounts/{account_id}",
        status=status,
    )


def setup_connected(
    *,
    account_id: str = "acct-1",
    refresh_token: str = REFRESH_SECRET,
) -> tuple[AccountRegistry, FakeVault, FakeEndpoint, TokenRefresher, AccountBinding]:
    vault = FakeVault()
    endpoint = FakeEndpoint()
    clock = lambda: T0  # noqa: E731
    registry = AccountRegistry(vault, clock=clock)
    binding = registry.connect(make_binding(account_id))
    vault.store(binding.credential_ref, StoredToken(refresh_token=SecretStr(refresh_token)))
    refresher = TokenRefresher(registry, vault, endpoint, clock=clock)
    return registry, vault, endpoint, refresher, binding


def test_account_status_and_binding_fields_exact() -> None:
    assert [s.value for s in AccountStatus] == [
        "CONNECTING",
        "CONNECTED",
        "EXPIRED",
        "CONSENT_REQUIRED",
        "REVOKED",
        "DISCONNECTED",
        "ERROR",
    ]
    binding = make_binding()
    assert set(AccountBinding.model_fields) == {
        "account_id",
        "owner_id",
        "provider",
        "issuer",
        "subject",
        "tenant_hint",
        "display_email",
        "alias",
        "granted_scopes",
        "local_tool_grants",
        "credential_ref",
        "status",
        "last_verified_at",
        "grant_version",
    }
    with pytest.raises(ValidationError):
        AccountBinding.model_validate({**binding.model_dump(), "access_token": ACCESS_SECRET})
    with pytest.raises(ValidationError):
        AccountBinding.model_validate({**binding.model_dump(), "alias": ""})
    with pytest.raises(ValidationError):
        binding.alias = "changed"  # type: ignore[misc]


def test_account_binding_rejects_non_keyring_credential_ref() -> None:
    payload = make_binding().model_dump()
    payload["credential_ref"] = "env://YANTRA_TOKEN"
    with pytest.raises(ValidationError):
        AccountBinding.model_validate(payload)


def test_connector_tool_contract() -> None:
    tool = ConnectorTool(
        name="mail.draft.create",
        account_ref="acct-1",
        required_provider_scopes=("gmail.compose",),
        required_local_scopes=("mail.draft.create",),
        input_schema={"type": "object", "properties": {"body": {"type": "string"}}},
        effect_class="write",
    )
    assert tool.account_ref == "acct-1"
    assert tool.effect_class == "write"


def test_account_key_ignores_display_email_change() -> None:
    first = make_binding(email="old@example.com")
    second = make_binding(email="new@example.com")
    assert first.account_key == second.account_key
    assert make_binding(tenant_hint="tenant-b").account_key != first.account_key
    assert make_binding(subject="sub-2").account_key != first.account_key
    assert len(first.account_key) == 64


def test_binding_repr_dump_and_json_contain_no_token() -> None:
    _registry, _vault, _endpoint, _refresher, binding = setup_connected()
    dumped = binding.model_dump()
    dumped_json = binding.model_dump_json()
    text = f"{binding!r} {dumped!r} {dumped_json} {binding}"
    for secret in (ACCESS_SECRET, REFRESH_SECRET):
        assert secret not in text
    assert "token" not in dumped
    assert "token" not in json.loads(dumped_json)


def test_select_wrong_owner_fails_and_no_silent_fallback() -> None:
    registry = AccountRegistry(FakeVault(), clock=lambda: T0)
    registry.connect(make_binding("acct-1", owner_id="owner-1"))
    registry.connect(make_binding("acct-2", owner_id="owner-1", subject="sub-2"))
    with pytest.raises(AccountNotFoundError):
        registry.select("owner-2", "acct-1")
    with pytest.raises(AccountSelectionError):
        registry.resolve_for_write("owner-1", "agent-1")
    with pytest.raises(AccountNotFoundError):
        registry.resolve_for_write("owner-1", "agent-1", "acct-missing")
    # wrong-owner explicit id never falls through to another account
    with pytest.raises(AccountNotFoundError):
        registry.resolve_for_write("owner-2", "agent-1", "acct-1")


def test_explicit_and_configured_default_resolution_with_preview() -> None:
    registry = AccountRegistry(FakeVault(), clock=lambda: T0)
    registry.connect(make_binding("acct-1", subject="sub-1"))
    registry.connect(make_binding("acct-2", subject="sub-2"))
    registry.set_default("owner-1", "agent-1", "acct-2")

    selected = registry.resolve_for_write("owner-1", "agent-1")
    assert selected.account_id == "acct-2"
    preview = registry.preview_for_write("owner-1", "agent-1")
    assert preview == WritePreviewAccount(
        account_id="acct-2", alias="Alias acct-2", display_email="user@example.com"
    )
    explicit = registry.resolve_for_write("owner-1", "agent-1", "acct-1")
    assert explicit.account_id == "acct-1"
    assert registry.preview_for_write("owner-1", "agent-1", "acct-1").account_id == "acct-1"
    # other owner/agent does not inherit the default
    with pytest.raises(AccountSelectionError):
        registry.resolve_for_write("owner-1", "agent-2")


def test_connect_lifecycle_and_duplicate_rejection() -> None:
    registry = AccountRegistry(FakeVault(), clock=lambda: T0)
    binding = make_binding()
    connected = registry.connect(binding)
    assert connected.status is AccountStatus.CONNECTED
    assert connected.last_verified_at == T0
    assert registry.get("acct-1") == connected
    with pytest.raises(AccountConflictError):
        registry.connect(make_binding("acct-1", subject="different"))
    with pytest.raises(AccountConflictError):
        registry.connect(make_binding("acct-2", subject="sub-1"))
    with pytest.raises(InvalidAccountStateError):
        registry.connect(make_binding("acct-3", status=AccountStatus.CONNECTED))


async def test_two_bindings_refresh_concurrently_and_independently() -> None:
    vault = FakeVault()
    endpoint = FakeEndpoint()
    endpoint.delay = 0.05
    clock = lambda: T0  # noqa: E731
    registry = AccountRegistry(vault, clock=clock)
    first = registry.connect(make_binding("acct-1", subject="sub-1"))
    second = registry.connect(make_binding("acct-2", subject="sub-2"))
    vault.store(first.credential_ref, StoredToken(refresh_token=SecretStr(REFRESH_SECRET)))
    vault.store(second.credential_ref, StoredToken(refresh_token=SecretStr(REFRESH_SECRET)))
    refresher = TokenRefresher(registry, vault, endpoint, clock=clock)

    await asyncio.gather(refresher.get_access_token("acct-1"), refresher.get_access_token("acct-2"))
    assert endpoint.max_active == 2
    assert sorted(call[0] for call in endpoint.calls) == ["acct-1", "acct-2"]
    assert refresher.cached_access("acct-1") is not None
    assert refresher.cached_access("acct-2") is not None
    assert registry.get("acct-1").status is AccountStatus.CONNECTED
    assert registry.get("acct-2").status is AccountStatus.CONNECTED


async def test_ten_concurrent_refreshes_hit_endpoint_once() -> None:
    registry, vault, endpoint, refresher, binding = setup_connected()
    endpoint.delay = 0.02
    tokens = await asyncio.gather(*(refresher.refresh("acct-1") for _ in range(10)))
    assert len(endpoint.calls) == 1
    assert all(token.get_secret_value() == ACCESS_SECRET for token in tokens)
    assert vault.records[binding.credential_ref].refresh_token.get_secret_value() == (
        ROTATED_REFRESH_SECRET
    )
    cached = refresher.cached_access("acct-1")
    assert cached is not None
    assert cached.get_secret_value() == ACCESS_SECRET


async def test_expiring_cached_access_triggers_refresh_and_skew_respected() -> None:
    registry, vault, endpoint, refresher, binding = setup_connected()
    now = T0
    clock = lambda: now  # noqa: E731
    refresher = TokenRefresher(registry, vault, endpoint, clock=clock, skew_seconds=60)
    await refresher.get_access_token("acct-1")
    await refresher.get_access_token("acct-1")
    assert len(endpoint.calls) == 1
    now = T0 + timedelta(hours=1) - timedelta(seconds=30)
    await refresher.get_access_token("acct-1")
    assert len(endpoint.calls) == 2


async def test_rotated_refresh_token_stored_and_vault_failure_keeps_old() -> None:
    registry, vault, endpoint, refresher, binding = setup_connected()
    await refresher.get_access_token("acct-1")
    stored = vault.records[binding.credential_ref]
    assert stored.refresh_token.get_secret_value() == ROTATED_REFRESH_SECRET

    # next rotation attempt fails at the vault; old refresh token must remain
    vault.fail_store = True
    endpoint_calls_before = len(endpoint.calls)
    with pytest.raises(TokenVaultError):
        await refresher.refresh("acct-1", force=True)
    assert len(endpoint.calls) == endpoint_calls_before + 1
    assert vault.records[binding.credential_ref].refresh_token.get_secret_value() == (
        ROTATED_REFRESH_SECRET
    )
    assert registry.get("acct-1").status is AccountStatus.ERROR
    assert refresher.cached_access("acct-1") is None


async def test_invalid_grant_marks_consent_required_and_drops_access() -> None:
    registry, _vault, endpoint, refresher, _binding = setup_connected()
    await refresher.get_access_token("acct-1")
    assert refresher.cached_access("acct-1") is not None
    endpoint.mode = "invalid_grant"
    with pytest.raises(InvalidGrantError):
        await refresher.refresh("acct-1", force=True)
    assert registry.get("acct-1").status is AccountStatus.CONSENT_REQUIRED
    assert refresher.cached_access("acct-1") is None


async def test_revoked_grant_marks_revoked_and_handle_revocation_cancels_actions() -> None:
    registry, _vault, endpoint, refresher, _binding = setup_connected()
    cancelled: list[str] = []
    refresher.register_pending_action_canceller(cancelled.append)
    await refresher.get_access_token("acct-1")
    endpoint.mode = "revoked"
    with pytest.raises(InvalidGrantError):
        await refresher.refresh("acct-1", force=True)
    assert registry.get("acct-1").status is AccountStatus.REVOKED
    assert refresher.cached_access("acct-1") is None

    registry2, _vault2, _endpoint2, refresher2, _binding2 = setup_connected()
    cancelled2: list[str] = []
    refresher2.register_pending_action_canceller(cancelled2.append)
    await refresher2.get_access_token("acct-1")
    refresher2.handle_revocation("acct-1")
    assert refresher2.cached_access("acct-1") is None
    assert cancelled2 == ["acct-1"]
    assert registry2.get("acct-1").status is AccountStatus.REVOKED


async def test_refresh_failure_does_not_leak_token_in_logs_or_errors(
    caplog: pytest.LogCaptureFixture,
) -> None:
    registry, _vault, endpoint, refresher, _binding = setup_connected()
    with caplog.at_level(logging.DEBUG):
        await refresher.get_access_token("acct-1")
        endpoint.mode = "boom"
        with pytest.raises(TokenRefreshError) as exc_info:
            await refresher.refresh("acct-1", force=True)
    assert ACCESS_SECRET not in str(exc_info.value)
    assert REFRESH_SECRET not in str(exc_info.value)
    logged = "\n".join(record.getMessage() for record in caplog.records)
    assert ACCESS_SECRET not in logged
    assert REFRESH_SECRET not in logged
    assert ROTATED_REFRESH_SECRET not in logged
    assert registry.get("acct-1").status is AccountStatus.ERROR


def test_refresh_logs_never_contain_tokens(caplog: pytest.LogCaptureFixture) -> None:
    registry, vault, _endpoint, refresher, binding = setup_connected()
    with caplog.at_level(logging.DEBUG):
        asyncio.run(refresher.get_access_token("acct-1"))
        registry.disconnect("owner-1", "acct-1")
    text = "\n".join(record.getMessage() for record in caplog.records)
    for secret in (ACCESS_SECRET, REFRESH_SECRET, ROTATED_REFRESH_SECRET):
        assert secret not in text
    assert ACCESS_SECRET not in repr(refresher) + repr(binding) + repr(vault)


def test_disconnect_revokes_grants_cancels_pending_and_deletes_vault() -> None:
    vault = FakeVault()
    revoker = Revoker()
    registry = AccountRegistry(vault, provider_revoker=revoker, clock=lambda: T0)
    binding = registry.connect(
        make_binding(local_tool_grants=("mail.draft.create", "calendar.write"))
    )
    vault.store(binding.credential_ref, StoredToken(refresh_token=SecretStr(REFRESH_SECRET)))
    registry.set_default("owner-1", "agent-1", "acct-1")
    cancelled: list[str] = []
    registry.register_pending_approval_canceller("owner-1", "acct-1", cancelled.append)

    result = registry.disconnect("owner-1", "acct-1")
    assert result.revoked is True
    assert revoker.calls == ["acct-1"]
    disconnected = registry.get("acct-1")
    assert disconnected.status is AccountStatus.DISCONNECTED
    assert disconnected.local_tool_grants == ()
    assert cancelled == ["acct-1"]
    assert vault.deleted == [binding.credential_ref]
    assert vault.records == {}
    # binding record and identity are retained; historical data is untouched
    assert disconnected.account_key == binding.account_key
    assert disconnected.granted_scopes == binding.granted_scopes
    with pytest.raises(AccountSelectionError):
        registry.resolve_for_write("owner-1", "agent-1")


def test_disconnect_without_revoker_returns_instructions() -> None:
    registry, vault, _endpoint, _refresher, binding = setup_connected()
    result = registry.disconnect("owner-1", "acct-1")
    assert result.revoked is False
    assert result.instructions is not None
    assert "google" in result.instructions
    assert ACCESS_SECRET not in result.instructions
    assert REFRESH_SECRET not in result.instructions
    assert vault.deleted == [binding.credential_ref]
    with pytest.raises(AccountNotFoundError):
        registry.disconnect("owner-2", "acct-1")


def test_keyring_token_vault_round_trip_with_fake_backend() -> None:
    class Backend:
        def __init__(self) -> None:
            self.data: dict[tuple[str, str], str] = {}

        def get_password(self, service: str, account: str) -> str | None:
            return self.data.get((service, account))

        def set_password(self, service: str, account: str, password: str) -> None:
            self.data[(service, account)] = password

        def delete_password(self, service: str, account: str) -> None:
            del self.data[(service, account)]

    manager = CredentialManager(keyring_backend=Backend())
    vault = KeyringTokenVault(manager)
    reference = "keyring://yantra-accounts/acct-1"
    assert vault.load(reference) is None
    vault.store(reference, StoredToken(refresh_token=SecretStr(REFRESH_SECRET), scope="gmail"))
    loaded = vault.load(reference)
    assert loaded is not None
    assert loaded.refresh_token.get_secret_value() == REFRESH_SECRET
    assert loaded.scope == "gmail"
    vault.delete(reference)
    assert vault.load(reference) is None


async def test_disconnect_drops_cached_access_token_immediately() -> None:
    registry, _vault, endpoint, refresher, _binding = setup_connected()
    first = await refresher.get_access_token("acct-1")
    assert first.get_secret_value() == ACCESS_SECRET
    assert len(endpoint.calls) == 1

    registry.disconnect("owner-1", "acct-1")

    assert refresher.cached_access("acct-1") is not None  # still held until next use
    with pytest.raises(AccountError):
        await refresher.get_access_token("acct-1")
    assert refresher.cached_access("acct-1") is None
    assert len(endpoint.calls) == 1
