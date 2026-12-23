FORCE-Task: T-F20-config-precedence
FORCE-Domain: configuration

# Goal
Repository: /Users/rishitsingh/Coding /Yantra (path has a space). Implement configuration precedence and epochs as a new package `src/yantra/config/`. Spec: dream_build.md 26.4 (config example and operations, lines 4334-4362) and 26.5 paragraphs 2-3 (lines ~4387-4400); read them first. Do not edit dream_build.md.

# Decisions
- Typed frozen Pydantic v2 schema for the runtime config sections in the example: runtime (storage: sqlite|memory|postgres_service, max_parallel_tasks auto|int bounded, resource_limits, max_delegation_depth, network_policy), providers (id, credential_ref), connect, remote and telemetry. Unknown keys are rejected unless an explicit migration is registered.
- Precedence layers, low to high: built-in defaults -> host detection -> environment settings -> owner -> agent -> workflow -> task -> explicit override. Merging is deterministic, and every field records which layer supplied it (provenance).
- Non-overridable constraints are intersections: the draft-only rule, provider policy, OS capabilities, owner policy, grant/scope, parent budget, resource ceiling and live revocation. A higher preference can only tighten, never expand authority; attempts are rejected with a typed error naming the layer.
- `ConfigRegistry.reload()` atomically creates a new epoch and validates before publishing (an invalid reload keeps the old epoch). Runs pin immutable preferences by epoch, but tightened safety constraints apply immediately to pinned runs.
- Secrets are references only (vault://, keyring://, env:// patterns as already used in the repo; check existing credential reference parsing under src/yantra and reuse it). A raw secret-looking value in config is rejected. Secrets resolve lazily. repr/diagnostics never contain resolved values. No plaintext fallback: when protected storage is unavailable, fail closed or use explicitly ephemeral in-memory.
- Validate budgets and resource constraints at load time. No new dependencies; YAML loading only if a YAML lib is already a dependency, otherwise accept dict/JSON/TOML (tomllib).

# Scope
src/yantra/config/**, tests/unit/test_v1_config*.py, docs/features/configuration-precedence.md. Do not touch src/yantra/distributed (a parallel lane).

# Red first
- Precedence order and provenance.
- A higher layer cannot expand a grant or budget.
- An unknown key is rejected.
- An invalid reload keeps the old epoch.
- A pinned run keeps its preferences but gets a tightened safety constraint.
- A raw secret is rejected.
- No secret appears in repr/diagnostics.
- The example config from the spec validates.

# Checks
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q tests/unit -k config && uv run pytest -q

# Reply
Files, test counts, deviations, LANE NOTES. Do not commit.
