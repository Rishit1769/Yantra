# Configuration precedence, constraints and epochs

## Overview
Layered runtime configuration implementing the YANTRA v1 spec sections 26.4 and 26.5 (configuration example, precedence, non-overridable constraints, atomic epochs and secret references). The package is a standalone, opt-in library surface in `src/yantra/config/`; it validates the specification's example configuration and does not yet drive runtime startup, distributed workers or persistence.

Status: implemented and tested in `src/yantra/config/` as an in-memory configuration registry with typed schema validation, provenance, constraint intersections, immutable epochs, per-run pinning and lazy secret-reference resolution. Not wired into runtime execution or distributed coordination.

## Functional requirements
1. `YANTRA-CONFIG-001`: Frozen Pydantic v2 schema for the spec 26.4 example: `runtime` (`storage`: `sqlite|memory|postgres_service`, `max_parallel_tasks`: `auto|1..1024`, `resource_limits`: `auto` or `{max_cpu_percent, max_memory_mb, max_processes}`, `max_delegation_depth`: `0..16`, `network_policy`: `default_deny|restricted_allowlist|unrestricted`), `providers` (`id`, `credential_ref`), `connect`, `remote` and `telemetry`, plus optional non-overridable `constraints`. Unknown keys are rejected unless an explicit versioned migration is registered.
2. `YANTRA-CONFIG-002`: Deterministic precedence low to high: built-in defaults -> host detection -> environment settings (`YANTRA_CONFIG_JSON`) -> owner -> agent -> workflow -> task -> explicit override. Every resolved leaf field records its supplying layer in `ConfigSnapshot.provenance`; constraint fields record the binding layer.
3. `YANTRA-CONFIG-003`: Non-overridable constraints are intersections: product draft-only rule (`draft_only`, default true), provider policy, OS capabilities, owner policy, grant scope, parent budget, resource ceiling and live revocation. Higher layers may only tighten; attempts to expand or remove a ceiling raise `ConstraintViolationError` naming the offending layer and constraint. `live_revocation` unions and also removes matching grants. `runtime.network_policy` and `runtime.max_delegation_depth` may only stay equal or become stricter than lower layers, and explicit runtime resource limits or parallelism above `resource_ceiling` are rejected.
4. `YANTRA-CONFIG-004`: `ConfigRegistry.reload()` validates a complete replacement before publishing a new epoch. Invalid schema, migrations, secrets or constraint expansions raise and leave the previous epoch, snapshot and stored layers unchanged. Both configs and constraint floors are monotonic across reloads: a published epoch cannot loosen constraints. `pin_run(run_id)` pins preferences to an epoch; `effective_for(pin)` keeps those preferences while applying the current tightened constraints immediately.
5. `YANTRA-CONFIG-005`: Secrets are references only: `env://NAME` and `keyring://service/account` reuse `yantra.security.credentials.CredentialReference`/`CredentialManager`; `vault://service/path` is validated by the config package and requires an approved external resolver. Raw secret-looking values anywhere in a layer payload raise `RawSecretRejectedError` without echoing the value; malformed references raise `InvalidSecretReferenceError`; resolution is lazy at `resolve_secret()` time. Missing protected storage fails closed (`CredentialError` subclasses) unless the caller explicitly supplies ephemeral in-memory entries. Resolved values never appear in config models, `repr` or `diagnostics()`.
6. `YANTRA-CONFIG-006`: Budgets, resource limits and schema types are validated at load time. `parse_config_document` accepts JSON or TOML (stdlib `tomllib`); no YAML parser or new dependency is introduced.

## Architecture
- `src/yantra/config/models.py`: frozen, extra-forbid Pydantic models and enums for layers, runtime/provider/connect/remote/telemetry preferences, constraint patches and intersections, snapshots, pinned runs and effective runs.
- `src/yantra/config/secrets.py`: secret reference parsing/validation, raw-secret detection, `SecretResolver` (env/keyring via existing `CredentialManager`, `vault://` via callback, explicit ephemeral store), safe descriptions.
- `src/yantra/config/registry.py`: `ConfigRegistry`, layer normalization, environment/host layer readers, versioned migrations, deep preference merge, constraint intersection checks, atomic reload, run pinning/effective resolution, diagnostics and JSON/TOML document parsing.
- `src/yantra/config/errors.py`: typed `ConfigError` subclasses (`UnknownConfigKeyError`, `ConfigValidationError`, `UnsupportedConfigVersionError`, `ConfigMigrationRequiredError`, `RawSecretRejectedError`, `InvalidSecretReferenceError`, `ConstraintViolationError`).
- `src/yantra/config/__init__.py`: public exports.

## Data flow
Layers (supplied mapping for host/env/owner/agent/workflow/task/override plus host detector and environment JSON) -> per-layer schema validation/migration/raw-secret scan -> preference deep merge with provenance -> constraint intersection with layer-named expansion rejection -> post-merge provider policy/revocation/resource-ceiling enforcement -> immutable `ConfigSnapshot` epoch. `reload()` builds the candidate from the previous snapshot's constraint floor and publishes only on success. `pin_run()` captures preferences and epoch; `effective_for()` combines them with the current snapshot's constraints.

## Configuration
The spec example validates directly as a layer payload:
```json
{
  "runtime": {
    "storage": "sqlite",
    "max_parallel_tasks": "auto",
    "resource_limits": "auto",
    "max_delegation_depth": 2,
    "network_policy": "default_deny"
  },
  "providers": [{"id": "chosen-provider", "credential_ref": "vault://provider/chosen"}],
  "connect": {"mode": "official_native", "accounts": []},
  "remote": {"enabled": false, "mode": "official_relay"},
  "telemetry": {"export_enabled": false}
}
```
Constraints are supplied under an optional `constraints` section with fields `draft_only`, `provider_policy`, `os_capabilities`, `owner_policy`, `grants`, `parent_budget` (`max_tokens`, `max_cost_micros`, `max_steps`), `resource_ceiling` and `live_revocation`. Environment settings are read from a JSON object in `YANTRA_CONFIG_JSON`. Schema versioning uses `schema_version` (current `1`); a lower version requires a registered migration callable from that version to the next.

## Security
- No raw credentials are accepted in configuration; every credential is an `env://`, `keyring://` or `vault://` reference. References reject userinfo, query data, fragments and ports, and raw-secret markers are rejected before schema validation with error messages that never echo the value.
- No plaintext fallback: unavailable protected storage fails closed; ephemeral credentials exist only in memory when explicitly provided and are never persisted or printed.
- `ConfigRegistry.diagnostics()` reports references, constraints, provenance and resolver counts only; it never resolves or includes secret values.
- Constraint intersections and monotonic reload floors prevent higher-precedence layers or later epochs from expanding grants, budgets, resource ceilings, capabilities, policies, network policy or delegation depth. Rejected attempts name the layer and constraint in the typed error.

## Error handling
All failures derive from `yantra.core.errors.ConfigurationError` via `ConfigError`. Schema/type/range failures raise `ConfigValidationError`; unknown keys raise `UnknownConfigKeyError`; unsupported/older schema versions raise `UnsupportedConfigVersionError`/`ConfigMigrationRequiredError`; authority expansion raises `ConstraintViolationError`; raw or malformed secrets raise `RawSecretRejectedError`/`InvalidSecretReferenceError`; secret resolution failures surface as `CredentialError` subclasses wrapped in `ConfigError` by the registry and directly by `SecretResolver`. Invalid reloads leave the registry state untouched.

## Known limitations
- Library-only: runtime startup, CLI flags, worker enrollment and PostgreSQL/Redis coordination are not wired to this registry in this slice.
- Registry state, epochs and pins are in memory; no durable persistence or multi-process synchronization is implemented.
- `vault://` resolution requires the embedding application to supply an approved vault resolver callback; no bundled vault client exists.
- Migrations are explicit Python callables registered by the caller; no migration discovery or automatic rewrite is provided.
- Host detection contributes only OS family/platform capability identifiers; container detection and live hardware/container resource probing are caller-supplied.
- YAML configuration files are not supported because no YAML library is a project dependency; JSON and TOML are accepted.

## Testing
`tests/unit/test_v1_config.py` covers the spec example (dict, JSON and TOML), full precedence and provenance across all layers, grant/budget/resource/provider/policy/network/delegation expansion rejection naming the layer, tightening intersections, live revocation and provider policy, unknown keys and explicit migrations, load-time budget/schema validation, atomic invalid reload keeping the previous epoch and constraint floor, pinned run preferences with tightened constraints, raw secret rejection without value leakage, lazy resolution and secret-free repr/diagnostics, fail-closed secret resolution, and environment layer validation.

## Dependencies
Existing `yantra.security.credentials` (`CredentialReference`, `CredentialManager`), `yantra.core.errors.ConfigurationError`, Pydantic v2 and stdlib `tomllib`/`json`. No new dependencies.
