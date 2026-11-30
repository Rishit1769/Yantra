# Compatibility Policy

Public SDK types, RPC schemas, event envelopes, persisted checkpoint formats, and skill/plugin manifests are independently versioned. Compatible additions are preferred; removing/renaming fields, changing semantics, or tightening validation in a breaking way requires a major version or migration. Deprecated APIs receive a documented window and replacement. Persisted data has explicit readers/migrations and rollback constraints; binary compatibility is not assumed across Python/TypeScript services.

Provider capability changes are data and may vary per deployment. Runtime must reject unsupported required features clearly. Checkpoints include producer schema/runtime version and cannot be resumed by an incompatible reader without an explicit migration. Release notes document schema/API impact and supported compatibility matrix. Policy becomes effective only after maintainers adopt a release process and test it.

## Canonical encoding and digests

New serialized objects use `yantra.core.serialization` for deterministic canonical JSON: UTF-8 without ASCII escaping, compact separators, object keys sorted by code point, and arrays kept in source order. Every encoded object carries `schema_version`, so a digest covers both the payload and its contract version; reordering object keys or changing the version changes the input to the digest only when intended (key order never changes it).

The helper enforces JSON primitives only: `null`, booleans, finite numbers, UTF-8 strings, and string-keyed objects/arrays. Application values must already be normalized by their schema validator — for example `1` and `1.0` remain distinct, as do Unicode strings that differ only in normalization form. Encoding rejects non-finite numbers, non-string keys, and other Python types instead of coercing them.

Limits default to 1 MiB encoded size, nesting depth 32, and 10,000 items per object or array; callers may lower them and every failure is explicit. Decoding additionally rejects duplicate object keys, malformed UTF-8, escaped lone surrogates (valid surrogate pairs are retained), and the non-standard `NaN`/`Infinity` constants before any schema validation runs; oversized input is rejected before UTF-8 decoding. Error messages carry no input payload or key material. This behavior is deterministic, offline, and locale-independent.

## Event schema versions

The current event schema version is exactly `"1"`. Events that omit `schema_version` retain version-one behavior for legacy payloads. Any other value fails closed.

`deserialize_event` remains strict: the payload passes through bounded canonical JSON decoding, then schema validation, so duplicate keys, malformed UTF-8, invalid constants, over-limit data, unknown event types, unknown fields, and unsupported versions are all rejected. A successfully deserialized event is a typed `ExecutionEvent`.

Forward-compatible consumers that only observe streams use `read_event_observation`. It returns an `ObservedEvent`, a distinct frozen observation type that preserves the full decoded document (including unknown event types and fields) and can never be used as an `ExecutionEvent` or carry execution authority. Known event types are still validated strictly, so a malformed known event fails; unknown event types are preserved instead of executed; unsupported schema versions fail closed.
