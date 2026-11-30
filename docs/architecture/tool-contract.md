# Tool Contract: Versioned Metadata and Bounded Invocation

Status: implemented for the YANTRA v1.0.0 F05 metadata/bounds slice. Exact
proposal binding, approval binding, single-use dispatch claims, delivery
prohibition, and the durable effect journal remain in their own scopes and are
not implemented by this contract.

This document describes the trust boundary around a registered tool, not the
authorization pipeline as a whole. Registration never authorizes an invocation,
and a schema advertised to a model is descriptive input for the model, never an
authority grant.

## Definition

`ToolDefinition` (src/yantra/tools/base.py) is an immutable Pydantic model with
`extra="forbid"` and `frozen=True`. Existing trusted Python registrations are
unchanged; the following fields are additive and defaulted:

| Field | Default | Meaning |
|---|---|---|
| `version` | `1` | Immutable explicit definition version, integer `>= 1` |
| `max_input_bytes` | `65536` | Canonical-JSON ceiling for both proposed and validated arguments |
| `max_output_bytes` | `65536` | Canonical-JSON ceiling for a JSON result |

Both byte ceilings are capped at the canonical JSON maximum of 1 MiB
(`MAX_CANONICAL_BYTES`). The remaining metadata from the specification
(name, description, schemas, handler reference, scopes, side-effect class,
timeout) keeps its established meaning.

## Registry resolution

`ToolRegistry` registers at most one definition per name; the name plus its
immutable version identifies the callable capability.

- `registry.get(name)` is the established lookup and keeps working unchanged.
- `registry.get(name, version=N)` resolves the exact version. A definition
  registered at a different version is reported as an unknown tool version
  (`ToolNotFoundError`), and the message contains no argument values.
- A requested version is never coerced, normalized, or widened to the nearest
  registered version.

The executor also accepts an optional `expected_version` for call sites that
already hold an authorized version. A mismatch returns
`tool_version_mismatch` before the execution authorization is consumed or any
handler or worker boundary is entered. Omitting the argument preserves existing
callers; the engine's existing definition-identity check remains authoritative
for configuration changes during a run.

## Bounded invocation

Ceilings are measured on the canonical JSON encoding produced by
`yantra.core.serialization`, wrapped as `{"payload": ..., "schema_version": ...}`
so the measured bytes are deterministic and include the contract label.

Input, in `ToolExecutor.execute`:

1. Resolve the definition and verify the engine-issued execution authority.
2. Check the original argument envelope against `max_input_bytes` before
   schema validation, including fields the schema may discard.
3. Validate arguments into the declared input model and check its serialized
   envelope again before dispatch.

A schema failure returns `invalid_arguments`; an exceeded ceiling returns
`tool_input_too_large`. Either way no handler runs and, for subprocess tools, no
worker is spawned. The model's own claims about size or version are never
consulted.

Output, for both the in-process and subprocess boundaries:

1. Validate against `output_model` when declared.
2. Require the value to be JSON.
3. Canonically encode and compare to `max_output_bytes`.

Schema or JSON failures return `invalid_output`; an exceeded ceiling returns
`tool_output_too_large`. The canonical encoder's depth (32) and per-collection
(10,000 item) limits are enforced by the same check, so an over-deep or
over-wide payload fails closed as a bound failure. A bounded-out or malformed
result is always an error observation, never a success, and the failure payload
carries a stable code and message only. The subprocess transport keeps its own
independent request and response limits (`ExecutionLimits`); the per-tool
ceilings are an additional, narrower contract, not a replacement.

Sync handlers still run off the event loop and cannot be forcibly stopped once
started, so the output ceiling bounds what is reported to the model and audited,
not the memory the handler may transiently allocate.

## Provider schema export

`ToolRegistry.export_provider_schemas()` remains the all-tools entry point.
`export_provider_schemas(names=[...])` exports an explicit selected subset in
stable name order and fails closed on an unrecognized name
(`ToolNotFoundError`). An empty selection exports nothing.

Each exported `ProviderToolSchema` contains only `name`, `description`, and
`parameters`. Version, scopes, risk level, side-effect class, handler
identifiers, timeout, and byte ceilings stay local. The engine's existing
authorization filter (`AgentExecutionEngine._schemas`) is unchanged and still
decides which permitted tools are advertised at all.

## Compatibility and limits

- Trusted in-process and named subprocess handlers register and execute as
  before; only the defaults above are added.
- No new dependency, runtime service, or untrusted code path is introduced.
- One registered version per name is enforced; registering a second definition
  under the same name still raises `DuplicateToolError`.
- This slice does not implement effect-class default policy, approval previews,
  argument-digest binding, claim consumption, delivery prohibition, or durable
  evidence. Those are specified separately and must not be inferred from this
  document.

## Verification

Covered by `tests/unit/test_v1_tool_contract.py`: immutable and invalid
versions, old and exact-version lookup, scoped export without metadata,
oversized input rejected before handler or worker entry, oversized and
malformed output reported as failures, version mismatch failing closed, and
dispatch authorization still required.
