"""Configuration precedence, constraints, epochs and secret-reference contracts."""

from __future__ import annotations

import json
from typing import Any

import pytest
from pydantic import SecretStr

from yantra.config import (
    ConfigError,
    ConfigLayer,
    ConfigMigrationRequiredError,
    ConfigRegistry,
    ConfigValidationError,
    ConstraintViolationError,
    InvalidSecretReferenceError,
    RawSecretRejectedError,
    SecretReference,
    SecretResolver,
    UnknownConfigKeyError,
    UnsupportedConfigVersionError,
    parse_config_document,
)
from yantra.core.errors import CredentialError, CredentialUnavailableError

EXAMPLE_CONFIG: dict[str, Any] = {
    "runtime": {
        "storage": "sqlite",
        "max_parallel_tasks": "auto",
        "resource_limits": "auto",
        "max_delegation_depth": 2,
        "network_policy": "default_deny",
    },
    "providers": [
        {"id": "chosen-provider", "credential_ref": "vault://provider/chosen"},
    ],
    "connect": {"mode": "official_native", "accounts": []},
    "remote": {"enabled": False, "mode": "official_relay"},
    "telemetry": {"export_enabled": False},
}


def test_spec_example_validates_as_layer_and_document() -> None:
    registry = ConfigRegistry(
        layers={ConfigLayer.OWNER: EXAMPLE_CONFIG},
        host_detector=lambda: {},
    )
    snap = registry.current()
    assert snap.epoch == 1
    assert snap.config.runtime.storage.value == "sqlite"
    assert snap.config.runtime.max_parallel_tasks == "auto"
    assert snap.config.runtime.max_delegation_depth == 2
    assert snap.config.runtime.network_policy.value == "default_deny"
    assert snap.config.providers[0].id == "chosen-provider"
    assert snap.config.providers[0].credential_ref == "vault://provider/chosen"
    assert snap.config.connect.mode == "official_native"
    assert snap.config.connect.accounts == ()
    assert snap.config.remote.enabled is False
    assert snap.config.telemetry.export_enabled is False
    assert snap.provenance["providers"] is ConfigLayer.OWNER

    toml_text = """
runtime.storage = "memory"
runtime.max_parallel_tasks = 2
runtime.max_delegation_depth = 1
runtime.network_policy = "default_deny"
connect.mode = "official_native"
remote.mode = "self_hosted"
telemetry.export_enabled = false
"""
    parsed_toml = parse_config_document(toml_text)
    parsed_json = parse_config_document(json.dumps(EXAMPLE_CONFIG))
    assert parsed_toml["runtime"]["storage"] == "memory"
    assert parsed_json["providers"][0]["credential_ref"] == "vault://provider/chosen"
    toml_registry = ConfigRegistry(
        layers={ConfigLayer.OWNER: parsed_toml},
        host_detector=lambda: {},
    )
    assert toml_registry.current().config.runtime.storage.value == "memory"


def test_precedence_order_and_provenance_for_every_layer() -> None:
    host_detector = lambda: {"runtime": {"max_parallel_tasks": 3}}  # noqa: E731
    layer_payloads: list[tuple[ConfigLayer, dict[str, Any]]] = [
        (ConfigLayer.OWNER, {"runtime": {"max_parallel_tasks": 5}}),
        (ConfigLayer.AGENT, {"runtime": {"max_parallel_tasks": 6}}),
        (ConfigLayer.WORKFLOW, {"runtime": {"max_parallel_tasks": 7}}),
        (ConfigLayer.TASK, {"runtime": {"max_parallel_tasks": 8}}),
        (ConfigLayer.OVERRIDE, {"runtime": {"max_parallel_tasks": 9}}),
    ]
    environment = {
        "YANTRA_CONFIG_JSON": json.dumps(
            {"runtime": {"max_parallel_tasks": 4, "storage": "memory"}}
        )
    }
    registry = ConfigRegistry(
        layers=dict(layer_payloads),
        environment=environment,
        host_detector=host_detector,
    )
    snap = registry.current()
    assert snap.config.runtime.max_parallel_tasks == 9
    assert snap.config.runtime.storage.value == "memory"
    assert snap.provenance["runtime.max_parallel_tasks"] is ConfigLayer.OVERRIDE
    assert snap.provenance["runtime.storage"] is ConfigLayer.ENVIRONMENT
    assert snap.provenance["runtime.max_delegation_depth"] is ConfigLayer.DEFAULTS
    assert snap.provenance["connect.mode"] is ConfigLayer.DEFAULTS
    assert snap.provenance["constraints.os_capabilities"] is ConfigLayer.DEFAULTS

    # Removing higher layers reveals each lower layer in precedence order.
    expectations: list[tuple[int, int, ConfigLayer]] = [
        (4, 8, ConfigLayer.TASK),
        (3, 7, ConfigLayer.WORKFLOW),
        (2, 6, ConfigLayer.AGENT),
        (1, 5, ConfigLayer.OWNER),
    ]
    for count, expected, expected_layer in expectations:
        selected = dict(layer_payloads[:count])
        reg = ConfigRegistry(
            layers=selected,
            environment=environment,
            host_detector=host_detector,
        )
        assert reg.current().config.runtime.max_parallel_tasks == expected
        assert reg.current().provenance["runtime.max_parallel_tasks"] is expected_layer

    env_only = ConfigRegistry(
        layers={},
        environment=environment,
        host_detector=host_detector,
    )
    assert env_only.current().config.runtime.max_parallel_tasks == 4
    assert env_only.current().provenance["runtime.max_parallel_tasks"] is ConfigLayer.ENVIRONMENT

    host_only = ConfigRegistry(layers={}, host_detector=host_detector)
    assert host_only.current().config.runtime.max_parallel_tasks == 3
    assert host_only.current().provenance["runtime.max_parallel_tasks"] is ConfigLayer.HOST


def test_higher_layer_cannot_expand_grants_budget_or_ceilings() -> None:
    owner = {
        "constraints": {
            "draft_only": True,
            "provider_policy": ["chosen-provider"],
            "os_capabilities": ["darwin", "posix", "network"],
            "owner_policy": ["conservative"],
            "grants": ["read", "write"],
            "parent_budget": {"max_tokens": 500, "max_cost_micros": 2000, "max_steps": 10},
            "resource_ceiling": {
                "max_cpu_percent": 50,
                "max_memory_mb": 512,
                "max_processes": 8,
            },
            "live_revocation": ["old-tool"],
        },
        "providers": [{"id": "chosen-provider", "credential_ref": "env://CHOSEN_KEY"}],
    }
    registry = ConfigRegistry(
        layers={ConfigLayer.OWNER: owner},
        environment={"CHOSEN_KEY": "redacted"},
        host_detector=lambda: {},
    )
    effective = registry.current().constraints
    assert effective.grants == frozenset({"read", "write"})
    assert effective.parent_budget.max_tokens == 500
    assert registry.current().provenance["constraints.grants"] is ConfigLayer.OWNER

    expansion_cases: list[tuple[ConfigLayer, dict[str, Any], str]] = [
        (
            ConfigLayer.TASK,
            {"constraints": {"grants": ["read", "write", "deploy"]}},
            "grants",
        ),
        (
            ConfigLayer.TASK,
            {"constraints": {"grants": None}},
            "grants",
        ),
        (
            ConfigLayer.TASK,
            {"constraints": {"parent_budget": {"max_tokens": 800}}},
            "parent_budget.max_tokens",
        ),
        (
            ConfigLayer.WORKFLOW,
            {"constraints": {"resource_ceiling": {"max_memory_mb": 1024}}},
            "resource_ceiling.max_memory_mb",
        ),
        (
            ConfigLayer.TASK,
            {"constraints": {"draft_only": False}},
            "draft_only",
        ),
        (
            ConfigLayer.AGENT,
            {"constraints": {"provider_policy": ["chosen-provider", "other"]}},
            "provider_policy",
        ),
        (
            ConfigLayer.AGENT,
            {"constraints": {"owner_policy": ["conservative", "permissive"]}},
            "owner_policy",
        ),
        (
            ConfigLayer.AGENT,
            {"constraints": {"os_capabilities": ["darwin", "posix", "network", "usb"]}},
            "os_capabilities",
        ),
        (
            ConfigLayer.WORKFLOW,
            {"runtime": {"network_policy": "unrestricted"}},
            "runtime.network_policy",
        ),
        (
            ConfigLayer.WORKFLOW,
            {"runtime": {"max_delegation_depth": 3}},
            "runtime.max_delegation_depth",
        ),
    ]
    for layer, payload, constraint in expansion_cases:
        with pytest.raises(ConstraintViolationError) as query:
            ConfigRegistry(
                layers={ConfigLayer.OWNER: owner, layer: payload},
                environment={"CHOSEN_KEY": "redacted"},
                host_detector=lambda: {},
            )
        assert query.value.layer == layer.value
        assert query.value.constraint == constraint
        assert registry.epoch == 1

    tightening = ConfigRegistry(
        layers={
            ConfigLayer.OWNER: owner,
            ConfigLayer.TASK: {
                "runtime": {"max_delegation_depth": 1},
                "constraints": {
                    "grants": ["read"],
                    "parent_budget": {"max_tokens": 200},
                    "resource_ceiling": {"max_memory_mb": 256},
                    "live_revocation": ["write"],
                },
            },
        },
        environment={"CHOSEN_KEY": "redacted"},
        host_detector=lambda: {},
    )
    tightened = tightening.current()
    assert tightened.constraints.grants == frozenset({"read"})
    assert tightened.constraints.parent_budget.max_tokens == 200
    assert tightened.constraints.parent_budget.max_cost_micros == 2000
    assert tightened.constraints.resource_ceiling.max_memory_mb == 256
    assert tightened.constraints.resource_ceiling.max_cpu_percent == 50
    assert tightened.constraints.live_revocation == frozenset({"old-tool", "write"})
    assert tightened.config.runtime.network_policy.value == "default_deny"
    assert tightened.config.runtime.max_delegation_depth == 1
    assert tightened.provenance["constraints.grants"] is ConfigLayer.TASK


def test_live_revocation_removes_grant_and_revokes_provider() -> None:
    registry = ConfigRegistry(
        layers={
            ConfigLayer.OWNER: {
                "constraints": {"grants": ["read", "write", "deploy"]},
                "providers": [{"id": "chosen-provider", "credential_ref": "env://KEY"}],
            },
            ConfigLayer.OVERRIDE: {"constraints": {"live_revocation": ["deploy"]}},
        },
        environment={"KEY": "redacted"},
        host_detector=lambda: {},
    )
    assert registry.current().constraints.grants == frozenset({"read", "write"})
    assert registry.current().constraints.live_revocation == frozenset({"deploy"})
    with pytest.raises(ConstraintViolationError) as query:
        ConfigRegistry(
            layers={
                ConfigLayer.OWNER: {
                    "constraints": {"live_revocation": ["chosen-provider"]},
                    "providers": [{"id": "chosen-provider", "credential_ref": "env://KEY"}],
                }
            },
            environment={"KEY": "redacted"},
            host_detector=lambda: {},
        )
    assert query.value.layer == "owner"
    assert query.value.constraint == "live_revocation"


def test_provider_policy_and_resource_ceiling_cover_runtime_preferences() -> None:
    with pytest.raises(ConstraintViolationError) as query:
        ConfigRegistry(
            layers={
                ConfigLayer.OWNER: {
                    "providers": [{"id": "other-provider", "credential_ref": "env://KEY"}],
                    "constraints": {"provider_policy": ["chosen-provider"]},
                }
            },
            environment={"KEY": "redacted"},
            host_detector=lambda: {},
        )
    assert query.value.layer == "owner"
    assert query.value.constraint == "provider_policy"

    with pytest.raises(ConstraintViolationError) as query:
        ConfigRegistry(
            layers={
                ConfigLayer.OWNER: {"constraints": {"resource_ceiling": {"max_memory_mb": 512}}},
                ConfigLayer.TASK: {"runtime": {"resource_limits": {"max_memory_mb": 1024}}},
            },
            host_detector=lambda: {},
        )
    assert query.value.layer == "task"
    assert query.value.constraint == "resource_ceiling.max_memory_mb"

    with pytest.raises(ConstraintViolationError) as query:
        ConfigRegistry(
            layers={
                ConfigLayer.OWNER: {"constraints": {"resource_ceiling": {"max_processes": 4}}},
                ConfigLayer.TASK: {"runtime": {"max_parallel_tasks": 6}},
            },
            host_detector=lambda: {},
        )
    assert query.value.layer == "task"
    assert query.value.constraint == "resource_ceiling.max_processes"

    constrained = ConfigRegistry(
        layers={
            ConfigLayer.OWNER: {"constraints": {"resource_ceiling": {"max_processes": 4}}},
            ConfigLayer.TASK: {"runtime": {"max_parallel_tasks": 4}},
        },
        host_detector=lambda: {},
    )
    assert constrained.current().config.runtime.max_parallel_tasks == 4


def test_unknown_keys_rejected_and_explicit_migration_allowed() -> None:
    with pytest.raises(UnknownConfigKeyError) as runtime_query:
        ConfigRegistry(
            layers={ConfigLayer.OWNER: {"runtime": {"storage": "sqlite", "surprise": True}}},
            host_detector=lambda: {},
        )
    assert runtime_query.value.path == "runtime.surprise"

    with pytest.raises(UnknownConfigKeyError) as top_query:
        ConfigRegistry(
            layers={ConfigLayer.OWNER: {"unknown_section": {}}},
            host_detector=lambda: {},
        )
    assert top_query.value.path == "unknown_section"

    with pytest.raises(UnknownConfigKeyError):
        ConfigRegistry(
            layers={ConfigLayer.OWNER: {"constraints": {"surprise": []}}},
            host_detector=lambda: {},
        )

    legacy = {"schema_version": 0, "telemetry_legacy": True}

    def migrate_v0(data: dict[str, Any]) -> dict[str, Any]:
        migrated = dict(data)
        legacy_flag = bool(migrated.pop("telemetry_legacy", False))
        migrated["telemetry"] = {"export_enabled": legacy_flag}
        return migrated

    with pytest.raises(ConfigMigrationRequiredError):
        ConfigRegistry(
            layers={ConfigLayer.OWNER: legacy},
            host_detector=lambda: {},
        )

    migrated = ConfigRegistry(
        layers={ConfigLayer.OWNER: legacy},
        migrations={0: migrate_v0},
        host_detector=lambda: {},
    )
    assert migrated.current().config.telemetry.export_enabled is True

    with pytest.raises(UnsupportedConfigVersionError):
        ConfigRegistry(
            layers={ConfigLayer.OWNER: {"schema_version": 99, "telemetry": {}}},
            migrations={0: migrate_v0},
            host_detector=lambda: {},
        )


def test_schema_and_budget_validation_at_load_time() -> None:
    invalid_payloads: list[dict[str, Any]] = [
        {"runtime": {"max_delegation_depth": 99}},
        {"runtime": {"max_delegation_depth": -1}},
        {"runtime": {"max_parallel_tasks": 0}},
        {"runtime": {"max_parallel_tasks": 1025}},
        {"runtime": {"max_parallel_tasks": True}},
        {"runtime": {"storage": "mysql"}},
        {"runtime": {"network_policy": "open"}},
        {"runtime": {"resource_limits": {"max_memory_mb": 0}}},
        {"runtime": {"resource_limits": {"max_cpu_percent": 101}}},
        {"runtime": {"resource_limits": {"max_memory_mb": True}}},
        {"providers": [{"id": "bad id", "credential_ref": "env://KEY"}]},
        {
            "providers": [
                {"id": "duplicate", "credential_ref": "env://KEY"},
                {"id": "duplicate", "credential_ref": "env://OTHER"},
            ]
        },
        {"constraints": {"draft_only": "yes"}},
        {"constraints": {"parent_budget": {"max_tokens": -5}}},
        {"constraints": {"parent_budget": {"max_tokens": True}}},
        {"constraints": {"resource_ceiling": {"max_processes": 0}}},
        {"constraints": {"grants": [""]}},
        {"connect": {"accounts": ["same", "same"]}},
        {"connect": {"accounts": ["has space"]}},
        {"connect": {"mode": "unofficial"}},
        {"remote": {"enabled": "yes"}},
        {"telemetry": {"export_enabled": 1}},
    ]
    for payload in invalid_payloads:
        with pytest.raises(ConfigError):
            ConfigRegistry(
                layers={ConfigLayer.OWNER: payload},
                environment={"KEY": "redacted", "OTHER": "redacted"},
                host_detector=lambda: {},
            )


def test_invalid_reload_keeps_previous_epoch_atomically() -> None:
    registry = ConfigRegistry(
        layers={
            ConfigLayer.OWNER: {"runtime": {"max_parallel_tasks": 4}},
        },
        host_detector=lambda: {},
    )
    first = registry.current()
    assert registry.epoch == 1

    second = registry.reload(layers={ConfigLayer.OWNER: {"runtime": {"max_parallel_tasks": 2}}})
    assert second.epoch == 2
    assert second.config.runtime.max_parallel_tasks == 2

    before = registry.current()
    bad_layers_cases: list[dict[ConfigLayer, dict[str, Any]]] = [
        {ConfigLayer.OWNER: {"runtime": {"unknown": 1}}},
        {ConfigLayer.OWNER: {"runtime": {"max_parallel_tasks": 0}}},
        {ConfigLayer.OWNER: {"constraints": {"draft_only": False}}},
    ]
    for bad_layers in bad_layers_cases:
        with pytest.raises(ConfigError):
            registry.reload(layers=bad_layers)
        assert registry.epoch == 2
        assert registry.current() is before
    assert second.config.runtime.max_parallel_tasks == 2

    # Grant floor from the failed reload was never published; a valid reload still works.
    third = registry.reload()
    assert third.epoch == 3
    assert third.config.runtime.max_parallel_tasks == 2
    assert third.constraints.grants is None

    # Once tightened in a published epoch, constraints cannot loosen on reload.
    fourth = registry.reload(
        layers={
            ConfigLayer.OWNER: {
                "runtime": {"max_parallel_tasks": 2},
                "constraints": {"grants": ["a"]},
            }
        }
    )
    assert fourth.constraints.grants == frozenset({"a"})
    before_loosen = registry.current()
    with pytest.raises(ConstraintViolationError) as query:
        registry.reload(
            layers={
                ConfigLayer.OWNER: {
                    "runtime": {"max_parallel_tasks": 2},
                    "constraints": {"grants": ["a", "b"]},
                }
            }
        )
    assert query.value.layer == "owner"
    assert registry.epoch == 4
    assert registry.current() is before_loosen
    del first


def test_pinned_run_keeps_preferences_but_receives_tightened_constraints() -> None:
    registry = ConfigRegistry(
        layers={
            ConfigLayer.OWNER: {
                "runtime": {"max_parallel_tasks": 4, "storage": "sqlite"},
                "telemetry": {"export_enabled": True},
                "constraints": {
                    "grants": ["read", "write", "deploy"],
                    "parent_budget": {"max_tokens": 1000, "max_steps": 20},
                },
            }
        },
        host_detector=lambda: {},
    )
    pinned = registry.pin_run("run-1")
    assert pinned.epoch == 1
    assert pinned.preferences.runtime.max_parallel_tasks == 4
    assert pinned.preferences.telemetry.export_enabled is True

    new_snapshot = registry.reload(
        layers={
            ConfigLayer.OWNER: {
                "runtime": {"max_parallel_tasks": 2, "storage": "sqlite"},
                "telemetry": {"export_enabled": False},
                "constraints": {
                    "grants": ["read"],
                    "parent_budget": {"max_tokens": 500},
                    "live_revocation": ["deploy"],
                },
            }
        }
    )
    assert new_snapshot.epoch == 2
    assert new_snapshot.config.runtime.max_parallel_tasks == 2

    effective = registry.effective_for(pinned)
    assert effective.pinned_epoch == 1
    assert effective.current_epoch == 2
    assert effective.preferences.runtime.max_parallel_tasks == 4
    assert effective.preferences.telemetry.export_enabled is True
    assert effective.preferences_provenance["runtime.max_parallel_tasks"] is ConfigLayer.OWNER
    assert effective.constraints.grants == frozenset({"read"})
    assert effective.constraints.parent_budget.max_tokens == 500
    assert effective.constraints.parent_budget.max_steps == 20
    assert effective.constraints.live_revocation == frozenset({"deploy"})
    assert effective.constraints_provenance["constraints.grants"] is ConfigLayer.OWNER

    # Pinning a second run after the new epoch uses the new preferences.
    pinned_later = registry.pin_run("run-2")
    assert pinned_later.epoch == 2
    assert pinned_later.preferences.runtime.max_parallel_tasks == 2


def test_raw_secrets_rejected_and_references_accepted() -> None:
    raw_values = [
        "sk-1234567890abcdefgh",
        "ghp_1234567890abcdefghijkl",
        "AKIAIOSFODNN7EXAMPLE",
        "Bearer abc.def.ghi",
        "-----BEGIN OPENSSH PRIVATE KEY-----",
    ]
    for raw in raw_values:
        with pytest.raises(RawSecretRejectedError) as query:
            ConfigRegistry(
                layers={
                    ConfigLayer.OWNER: {
                        "providers": [{"id": "chosen-provider", "credential_ref": raw}]
                    }
                },
                host_detector=lambda: {},
            )
        assert raw not in str(query.value)
        assert query.value.path == "providers[0].credential_ref"

    with pytest.raises(RawSecretRejectedError) as query:
        ConfigRegistry(
            layers={
                ConfigLayer.OWNER: {
                    "providers": [{"id": "chosen-provider", "credential_ref": "env://KEY"}],
                    "connect": {"accounts": ["sk-1234567890abcdefgh"]},
                }
            },
            host_detector=lambda: {},
        )
    assert query.value.path == "connect.accounts[0]"
    assert "sk-1234567890abcdefgh" not in str(query.value)

    for malformed in [
        "chosen-provider",
        "file:///tmp/secret",
        "vault://provider",
        "vault://user:pass@provider/chosen",
        "vault://provider/chosen?token=abc",
        "env://",
        "keyring://service",
        "keyring://user:pass@service/account",
        "https://example.invalid/key",
    ]:
        with pytest.raises((InvalidSecretReferenceError, RawSecretRejectedError)):
            ConfigRegistry(
                layers={
                    ConfigLayer.OWNER: {
                        "providers": [{"id": "chosen-provider", "credential_ref": malformed}]
                    }
                },
                host_detector=lambda: {},
            )

    valid = [
        "env://PROVIDER_API_KEY",
        "keyring://yantra/provider",
        "vault://provider/chosen",
        "vault://team/provider/chosen",
    ]
    for reference in valid:
        registry = ConfigRegistry(
            layers={
                ConfigLayer.OWNER: {
                    "providers": [{"id": "chosen-provider", "credential_ref": reference}]
                }
            },
            host_detector=lambda: {},
        )
        assert registry.current().config.providers[0].credential_ref == reference
        assert str(SecretReference.parse(reference)) == reference


def test_no_secret_value_in_repr_diagnostics_or_config() -> None:
    secret_value = "ephemeral-vault-secret-value-123"
    calls: list[str] = []

    def vault_resolver(reference: SecretReference) -> SecretStr:
        calls.append(str(reference))
        return SecretStr(secret_value)

    resolver = SecretResolver(
        vault_resolver=vault_resolver,
        ephemeral={"env://EPHEMERAL_KEY": "ephemeral-only-secret"},
    )
    registry = ConfigRegistry(
        layers={
            ConfigLayer.OWNER: {
                "providers": [
                    {"id": "chosen-provider", "credential_ref": "vault://provider/chosen"},
                    {"id": "env-provider", "credential_ref": "env://EPHEMERAL_KEY"},
                ],
            }
        },
        environment={},
        host_detector=lambda: {},
        secret_resolver=resolver,
    )
    # Resolution is lazy: constructing and diagnosing do not touch vault storage.
    assert calls == []
    diagnostics_text = repr(registry.diagnostics())
    assert secret_value not in diagnostics_text
    assert "ephemeral-only-secret" not in diagnostics_text
    assert "vault://provider/chosen" in diagnostics_text
    assert calls == []

    snapshot = registry.current()
    for text in [
        repr(registry),
        repr(snapshot),
        str(snapshot.config),
        repr(resolver),
        repr(resolver.describe()),
    ]:
        assert secret_value not in text
        assert "ephemeral-only-secret" not in text

    resolved = registry.resolve_secret("vault://provider/chosen")
    assert resolved.get_secret_value() == secret_value
    assert calls == ["vault://provider/chosen"]
    ephemeral = registry.resolve_secret("env://EPHEMERAL_KEY")
    assert ephemeral.get_secret_value() == "ephemeral-only-secret"
    assert "**********" in repr(resolved)
    assert secret_value not in repr(registry.diagnostics())
    assert calls == ["vault://provider/chosen"]


def test_secret_resolution_fails_closed_without_protected_storage() -> None:
    resolver = SecretResolver(environment={})
    with pytest.raises(CredentialUnavailableError):
        resolver.resolve("vault://provider/chosen")
    with pytest.raises(CredentialError):
        resolver.resolve("env://MISSING_KEY")
    with pytest.raises(CredentialError):
        resolver.resolve("keyring://yantra/missing")

    env_resolver = SecretResolver(environment={"PROVIDER_KEY": "env-value"})
    assert env_resolver.resolve("env://PROVIDER_KEY").get_secret_value() == "env-value"

    registry = ConfigRegistry(
        layers={
            ConfigLayer.OWNER: {
                "providers": [
                    {"id": "chosen-provider", "credential_ref": "vault://provider/chosen"}
                ]
            }
        },
        environment={},
        host_detector=lambda: {},
    )
    with pytest.raises(ConfigError):
        registry.resolve_secret("vault://provider/chosen")
    with pytest.raises(RawSecretRejectedError):
        registry.resolve_secret("sk-1234567890abcdefgh")


def test_environment_layer_requires_json_object_and_valid_schema() -> None:
    with pytest.raises(ConfigError):
        ConfigRegistry(
            layers={},
            environment={"YANTRA_CONFIG_JSON": "not json"},
            host_detector=lambda: {},
        )
    with pytest.raises(ConfigError):
        ConfigRegistry(
            layers={},
            environment={"YANTRA_CONFIG_JSON": "[]"},
            host_detector=lambda: {},
        )
    with pytest.raises(UnknownConfigKeyError):
        ConfigRegistry(
            layers={},
            environment={"YANTRA_CONFIG_JSON": json.dumps({"runtime": {"typo": 1}})},
            host_detector=lambda: {},
        )
    with pytest.raises(ConfigValidationError):
        ConfigRegistry(
            layers={},
            environment={"YANTRA_CONFIG_JSON": json.dumps({"runtime": {"max_parallel_tasks": 0}})},
            host_detector=lambda: {},
        )
