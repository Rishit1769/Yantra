# Skill Engine

Skills package approved instructions and resources with metadata and declared tool capabilities. The engine resolves immutable versions, validates compatibility and permissions, applies trust labels, then loads bounded content into context. A skill does not grant permissions; the runtime policy and caller principal remain authoritative.

```mermaid
flowchart LR
  Source[Local/imported/generated candidate] --> Parse[Manifest and content validation]
  Parse --> Review[Permission and provenance review]
  Review -->|approved| Registry[Versioned registry]
  Review -->|reject/quarantine| Quarantine[Untrusted]
  Registry --> Resolve[Resolve pinned compatible version]
  Resolve --> Load[Load bounded instructions/resources]
  Load --> Context[Agent context with provenance]
```

Manifest schema and `SKILL.md` convention are specified in [skill manifest](../specifications/skill-manifest.md). Executable code is not permitted by default. AI-generated skill candidates require human review; learning never escalates privileges or publishes automatically. See [skill security](../security/skill-security.md).

## Package input seam (implemented)

`yantra.skills.manifest` and `yantra.skills.package` implement the package-input stage: validated manifest parsing plus immutable binding of the declared instruction document and resources. Registry approval and dependency resolution live in `yantra.skills.registry` (below); context compilation, persistence and execution remain separate.

### Manifest

`parse_skill_manifest` accepts bounded JSON text/bytes or an in-memory mapping and returns a typed `SkillManifest`. YAML/TOML are not parsed; a YAML manifest must be converted to JSON before it reaches this seam, so no alternate grammar is trusted. Validation is strict:

- `schema_version` must be `"1"`; any other value is an explicit unsupported-schema error.
- Unknown fields fail the manifest. Approval, trust, grant and review fields are therefore unrepresentable; a package cannot self-assert review state.
- `skill_id`, semantic-numeric `version`, `runtime_compatibility`, `instructions` and `provenance` are required. `requires_tools`, `requested_scopes` and `dependencies` default to empty and are declarations only.
- `runtime_compatibility` is a bounded comparator list (`>=`, `<=`, `>`, `<`, `==`, `!=`; at most eight clauses) over a dotted runtime version. An unmet range raises an explicit incompatible-skill error.
- Dependencies must be exact numeric versions and are bounded in count; self-dependency and duplicate declarations are refused. Cross-package cycle detection and digest locking remain the registry's responsibility.
- `tags` is optional discovery metadata: at most eight lowercase tags of at most 32 characters, duplicates refused and stored sorted. The key is omitted from the digest document when absent, so every already-valid tagless manifest keeps its exact prior manifest and package digest.
- Every resource declares a lowercase SHA-256, an allowed static media type (`text/*`, `application/json`, and small image types) and an optional exact size.
- The manifest digest is a canonical JSON SHA-256 (`skill.manifest/1`) over all normalized fields, so equal manifests digest identically on every host.

### Paths

`require_safe_skill_path` applies host-independent rules to every instruction, resource and package path: relative forward-slash paths only, no absolute, drive, UNC or `file:stream` form, no backslash separator, no `.`/`..`/empty segment, no control character, no Windows device name (`CON`, `NUL`, `COM1`-`COM9`, `LPT1`-`LPT9`, ...), no trailing dot or space, and explicit length, segment-count and segment-length bounds.

### Package binding

`load_skill_package` binds a manifest to either a `{relative path: bytes}` mapping or a local directory and returns `SkillPackage`:

- Directory traversal is pinned to descriptors. The root is opened with `O_DIRECTORY | O_NOFOLLOW` and its device/inode is rechecked; every subdirectory is opened relative to its verified parent descriptor with the same flags and rechecked; entries are streamed one at a time so the entry cap bounds actual consumption instead of materialising the listing.
- Each file is opened relative to its verified parent with `O_NOFOLLOW | O_NONBLOCK`, then rechecked by `fstat` for regular-file type and matching device/inode before any byte is read, and again after the read for size and identity. A swap between inspection and open therefore fails closed, and a file replaced by a FIFO cannot block the read.
- Symbolic links, junctions/reparse points, devices, FIFOs, sockets, substitutes and any other non-regular file fail the package. A host that cannot provide directory-relative opens, no-follow flags and descriptor scanning is refused with `SkillPackageUnsupportedHostError`; there is no unprotected path-based fallback. In-memory mappings are unaffected by host capabilities.
- Duplicate paths are refused case-insensitively. Every file must be the declared instruction document or a declared resource; undeclared files are refused.
- Declared executable content is refused. Executable payloads are also detected by content (ELF, PE, Mach-O, Java class, shebang) and refused even when named like a document.
- Every resource must carry exactly the declared SHA-256 and, when declared, the declared size. Missing, extra or altered bytes are integrity failures; no partial package is returned.
- The instruction document must be non-empty, NUL-free UTF-8. It and all resource content are returned as inert bytes; nothing parses, imports or executes them.
- Per-file, instruction, aggregate-byte, file-count, resource-count and manifest-size bounds are explicit and ceiling-checked (`SkillPackageLimits`).
- The package digest is a canonical JSON SHA-256 (`skill.package/1`) over the manifest digest, the instruction document and the sorted resource descriptors. Identical bytes and an identical manifest produce the identical digest regardless of mapping order or filesystem metadata. `verify_skill_package` re-derives it and requires an exact match.

### Deliberate exclusions

- No archive is opened or expanded. A ZIP/TAR member is an ordinary file and is refused as undeclared or by media type; there is no expansion rule to bound because expansion is out of scope.
- No executable extension, plugin registration, dependency installation, network access, tool grant or scope escalation is possible through this seam.
- Windows parity is written for but not claimed: only POSIX hosts are exercised by the current tests. The directory loader refuses hosts that do not expose the pinned-traversal primitives rather than approximating them.

## Registry, review and resolution (implemented)

`yantra.skills.registry.SkillRegistry` is a bounded, thread-safe in-process host registry for exact skill versions. It reuses the validated `SkillPackage`/`SkillManifest` seam; it does not re-parse bytes or execute anything.

### Immutable versions and independent review

- `import_candidate(principal, package)` rechecks manifest integrity, every file digest/size, module totals and the canonical package digest, then indexes the version as `QUARANTINED`. Importing never approves.
- A `(owner_id, tenant_id, skill_id, version)` key pins exactly one package digest. Re-importing the identical package is idempotent; a different digest for the same version raises `SkillVersionConflictError`.
- `approve` and `revoke` require a separate `SkillReviewAuthority` supplied by the trusted host and the exact package digest the reviewer inspected. A mismatch raises `SkillReviewMismatchError`; a revoked version cannot be re-approved in this unit.
- The verifier is installed on the `SkillRegistry` at construction, not carried by the per-call authority. The authority supplies only bounded reviewer/policy labels and cannot bring its own permissive check. Before any state change the registry builds a `SkillReviewRequest` from its own record and the authenticated principal — the exact `SkillReviewAction` (`approve`/`revoke`), owner, tenant, reviewer and policy references, `skill_id`, version, package digest, declared scopes and declared tool requirements — and requires the host verifier to return `True` for exactly those facts. A refusal, a non-`True` result or a verifier exception raises `SkillReviewUnverifiedError` and leaves the record unchanged.
- Because the request binds the actual owner and tenant, the same skill identity, version and digest reviewed for one principal cannot authorize another principal, even when the package bytes and review labels are identical. A registry built without a verifier still accepts quarantined imports but fails approval and revocation closed.
- A `generated` candidate additionally requires a trusted `SkillCandidateEvaluator` installed on the registry at construction, separate from the human review verifier. Before approval the registry builds a `SkillCandidateEvaluationRequest` from its own record and principal and requires the evaluator to return `True` after re-running its own bounded, deterministic cases over that exact package. A missing, raising or non-confirming evaluator raises `SkillEvaluationUnverifiedError` and leaves the version `QUARANTINED`, even when review is complete. A report, label or digest supplied by the operation, the model or the package itself is never accepted as evaluation. Local and imported candidates keep the review-only path.
- Review state is registry metadata, never a package field. The manifest still has no representable approval, trust or grant field.
- Records are scoped to the authenticated `Principal` owner and tenant. A foreign principal receives the same answer as a missing record, so ownership cannot be probed.

### Exact dependency resolution

`resolve(principal, policy, skill_id, version, runtime_version=..., available_tools=...)` accepts an exact root version and walks exact dependency versions only:

- Every node and dependency must be present, approved and not revoked. A dependency that declares a `sha256` must match the registered package digest exactly.
- Cycles raise `SkillDependencyCycleError`; exceeding the configured depth, node count or registry record/version bounds raises `SkillRegistryLimitExceededError`.
- Each package is rechecked against the requested runtime. Results are sorted by `(skill_id, version)` and carry a canonical `skill.resolution/2` digest over the root, all version locks, the effective scopes, the effective tools and the runtime version. Import order and filesystem metadata cannot change the result.

### Scope intersection and prohibited capabilities

- Declared `requested_scopes` across the resolved graph are intersected with an existing `PolicyContext`. A denied scope raises `SkillScopeDeniedError`; a missing or approval-required scope raises `SkillScopeUnmetError`.
- Declared `requires_tools` across the resolved graph must be a subset of the `available_tools` the caller reports for this host and run (default: none). A missing tool raises `SkillToolUnavailableError` before any package is returned. `effective_tools` is exactly the declared requirements that were available; it is not a tool grant.
- `effective_scopes` is exactly the intersection. Resolution never returns a grant, approval token or scope beyond what the graph declared, so a skill cannot elevate authority.
- A `requested_scopes` or `requires_tools` token that denotes mail delivery (for example `email.send`, `mail.delivery`, `smtp.submit`, or a prefixed form such as `connector.email.send`) raises `SkillProhibitedCapabilityError` before any policy field is consulted, even when the policy grants it or the package was approved.

### Bounded metadata discovery

`discover(principal, query=SkillDiscoveryQuery(...))` returns one bounded page of metadata for the authenticated principal. It is read-only and deliberately narrower than resolution:

- Records are filtered by the principal's owner and tenant before any other work. A foreign principal sees neither entries nor a count, so discovery cannot be used as an existence oracle.
- Each `SkillMetadataEntry` carries only `skill_id`, `version`, `tags`, declared scopes and tools, provenance, the compatibility text, review **state**, and the package/manifest digests. It never carries package bytes, instruction text, reviewer or policy references, a grant or an approval token, and it never activates or resolves a skill.
- Filters are bounded and typed: `name` is a case-insensitive substring of `skill_id`, `tags` and `capabilities` are all-required (AND) filters over declared metadata, and `version` is an exact match. A malformed name, tag, capability token, version, cursor or limit raises `SkillRegistryInvalidError`; oversized filter sets raise `SkillRegistryLimitExceededError`.
- Ordering is deterministic by `(skill_id, numeric version)` and independent of import order. `limit` (default 50, ceiling 256) bounds the page; `truncated` and an opaque `next_cursor` of the form `skill_id@version` continue strictly after the last returned entry. Walking the pages yields exactly the single-page listing.
- Review state is exposed as status only. Quarantined and revoked versions remain discoverable (so a caller can see *why* something is unavailable) but carry no authority; use still requires `resolve` against current policy.

### Metadata-only index and lazy resource loading

- `index_candidate(principal, SkillPackageIndex(...))` registers an exact version from a validated bounded `SkillManifest`, the host-pinned canonical package digest and an opaque `SkillPackageHolder`. Indexing reads no instruction or resource byte; discovery and review-state reads never call a loader. An optional host-pinned instruction SHA-256 and size let a selected instruction be verified without materialising the whole package.
- Deferred records store only bounded metadata and the opaque holder. Approval still requires the independently installed review verifier and exact digest. A `generated` candidate must be materialised so the independent `SkillCandidateEvaluator` can re-run its current cases; the registry refuses to approve an unevaluated deferred generated candidate.
- `resolve_metadata(principal, policy, skill_id, version, runtime_version=..., available_tools=...)` runs exactly the same graph, approval/revocation, compatibility, dependency-pin, scope and tool checks as `resolve` but returns only metadata and digests (including the root manifest). It never materialises a package and never calls the package loader, so a host can bind a run pin before any byte is requested.
- `load_selected_resources(principal, policy, skill_id, version, runtime_version=..., paths=(...), available_tools=..., expected_resolution_digest=None)` rechecks the complete exact graph, approval/revocation, runtime compatibility, dependency pins, scope intersection and available tools from stored metadata *before* asking the host loader for anything. An optional `expected_resolution_digest` is compared against the freshly computed graph digest inside the same lock immediately before any loader callback; a stale graph pin raises `SkillResolutionPinMismatchError` with zero reads. If any check fails, the loader is never called.
- Only the explicitly selected declared paths are requested from `SkillPackageLoader.load(holder, manifest, paths)`. Extra, missing, foreign, non-bytes or digest/size-mismatched output raises `SkillRegistryIntegrityError`; a raising loader or a selected instruction without a pinned digest raises `SkillPackageUnavailableError`. Returned bytes are inert lower-trust content and add no authority.
- `resolve(...)` keeps its existing return contract: for a deferred record it materialises every declared path after the same graph and policy checks and requires the re-derived canonical package digest to equal the pinned digest. Hosts that must avoid reading unselected resources use `load_selected_resources` instead.
- The loader is host-owned, optional and read-only. The registry never fetches over a network, installs a dependency, expands an archive or infers a scope/tool grant from loaded content.

### Limits and known limitations

- Defaults: 16 versions per skill, 128 records, depth 8 and 32 resolved skills, all with explicit ceilings. Manifests remain bounded by the package seam; one lazy selection is bounded to 32 declared paths.
- This unit is in-process only. Records are lost on restart; persistence, CLI, reviewer authentication, durable audit events and context integration are separate units. Discovery is implemented here as a bounded metadata read over the same in-process records.
- The in-process registry may retain an already-validated `SkillPackage` for fixtures and explicit temporary use, or index only metadata plus an opaque holder and lazily load/verify bytes for an authorized selection. A persistent adapter must still supply exact bytes and cannot rely on process-local state.
- Version ranges, prereleases, automatic upgrades and rollback-to-prior selection are not implemented. Callers select an exact approved version.
- No package content is executed or installed, and no external marketplace exists. Instructions and resources remain inert lower-trust inputs for a future context compiler.
- Focused evidence lives in `tests/unit/test_v1_skill_registry.py`; macOS/POSIX behaviour is exercised, and Windows parity is not claimed.

## Builder and offline evaluation (implemented)

`yantra.skills.builder.SkillBuilder` is the developer-facing seam for the ordinary and generated candidate paths. It reuses the manifest parser and package loader, and it never approves, activates, registers a tool or widens a scope.

### Create and edit

- `build(manifest, files)` parses a bounded manifest and binds it to an exact file mapping or local directory through `load_skill_package`, returning an immutable `SkillPackage`.
- `edit(previous, manifest=..., files=...)` re-verifies `previous` against its own manifest, file digests and package digest first, then returns a new immutable package. Omitting `manifest` or `files` reuses the prior validated value, so an ordinary instruction or resource edit yields a new package digest while leaving the prior package untouched. Updating a declared version is the caller's decision; the registry still pins one digest per `(owner, tenant, skill_id, version)`.
- `verify(package)` re-derives the manifest, every file digest/size, the package total and the canonical package digest, and requires an exact match. A tampered prior package cannot be used as an edit base.
- `skill_package_files(package)` returns a fresh `{path: bytes}` copy for preparing an explicit edit. It is inert data.

### Bounded offline evaluation cases

Cases are configured by the trusted host at builder construction, never derived from package bytes, model output or a per-call request.

- Each `SkillEvaluationCase` has a bounded `case_id`, an optional bounded description and one to sixteen `SkillCaseExpectation` items. A case set is sorted by `case_id`, duplicate identifiers are refused, and the count is bounded (`max_cases`, ceiling 128).
- The fixed checks are inert: `instructions_contains`, `resource_contains`, `resource_present`, `manifest_field_equals` over an allow-list of immutable fields (`schema_version`, `skill_id`, `version`, `runtime_compatibility`, `instructions`, `provenance`), and `tag_declared`. A check can never name review state, a grant, a tool or a scope.
- `evaluate(package)` re-verifies the package, runs every case independently (one failing case does not hide the others) and decodes only UTF-8 text. A missing or non-text resource fails that case; nothing is executed, imported, fetched or invoked.
- A report carries the exact package digest, manifest digest, case-set digest, every outcome and a canonical `skill.evaluation/1` digest. The case set is digested canonically as `skill.evaluation.cases/1` and is independent of configuration order. An empty case set never passes.

### Evidence-bound quarantine import

- `import_candidate(registry, principal, package, evidence=...)` verifies the package again and delegates to `SkillRegistry.import_candidate`, so the candidate always starts `QUARANTINED`.
- A `generated` candidate must present a report whose package and manifest digests match exactly, whose case-set digest matches the builder's current configuration, whose report digest is self-consistent and whose current re-evaluation passes. A missing, stale, failing or foreign report raises `SkillEvaluationEvidenceError` and nothing is imported.
- Evidence supplied for a `local` or `imported` candidate is held to the same exact standard. A local or imported candidate may still be hand-imported directly through the registry, which keeps existing callers working.
- The builder exposes no `approve`, `revoke` or resolution method. Approval still requires the separate host verifier and authority, and resolution still intersects declared scopes and tools with current policy, so evidence is never a grant.

### Trusted approval-time evaluation

- `SkillBuilder.confirm(request)` implements the registry's `SkillCandidateEvaluator` port, so a host may install the same builder on the `SkillRegistry`. It accepts only a registry-built `SkillCandidateEvaluationRequest`, requires `generated` provenance and exact package/manifest digests, then calls `evaluate` itself and returns `True` only when every currently configured case passes.
- The port never reads an operation-supplied report, reviewer label or self-declared digest. Consequently direct `SkillRegistry.import_candidate` of a generated package cannot be approved by human review alone: without the installed evaluator, or with a failing or stale case set, approval raises `SkillEvaluationUnverifiedError` and the candidate remains quarantined.
- Evaluation at approval is a test result, not an authority. It cannot add a scope, tool or grant; resolution still applies the same host policy intersection.

### Limits and known limitations

- Case sets, expectations, identifiers, descriptions and expectation text are bounded; the canonical case and report documents have a fixed size ceiling. Package byte/file/resource bounds are the loader's existing `SkillPackageLimits`.
- Cases check only static package facts and UTF-8 resources. There is no model-behaviour evaluation, no tool execution, no network access and no provider call.
- Draft synthesis from retained workflows is a separate unit and is not implemented here.
- Focused evidence lives in `tests/unit/test_v1_skill_builder.py`; macOS/POSIX behaviour is exercised, and Windows parity is not claimed.

## Explicit skill resource supplements (implemented)

`yantra.skills.supplements.SkillSupplementAdapter` is an opt-in host adapter that implements `yantra.runtime.supplements.HostSupplementPort`. Nothing constructs or installs it automatically; a host must bind one authenticated principal, exact run pins and its own live providers.

### Construction

- Each `SkillResourceSelection` pins an exact `skill_id`, numeric `version`, package and manifest digests, the dependency-resolution digest, and one to eight safe declared paths. Duplicate skills/versions and duplicate paths are refused, and the total configured path set is bounded by `MAX_HOST_SUPPLEMENTS`.
- Policy and available tools are passed as callables, not snapshots, so the adapter observes revocation of a scope or loss of a tool on the next turn. The clock is a host callable that must return an aware timestamp; the adapter never reads system time itself.
- A malformed registry, principal, runtime version, selection, provider or byte bound raises `SkillSupplementInvalidError` before any turn is served.

### Per-turn behaviour

- Only the predefined `agent.model-turn` purpose is accepted, and the request owner, tenant and instance must exactly match the bound principal. A mismatch raises `SkillSupplementInvalidError`; a bound foreign principal cannot resolve the pins at all.
- Every selected root is first re-resolved from metadata through `SkillRegistry.resolve_metadata` with current policy and the intersection of the host catalogue and this turn's authorized tools. Approval, revocation, compatibility and the full dependency graph are checked each turn without invoking any package loader.
- The fresh root identity and all three digests must match the captured pins before any byte is requested. This binds the complete dependency graph and its effective scopes and tools against the run pin, so a mismatched or revoked pin fails with zero loader reads.
- Only the explicitly selected declared paths of that exact package are then loaded through `SkillRegistry.load_selected_resources` with the captured resolution digest, which rechecks the graph and compares the digest inside its lock immediately before asking the host loader for exactly those paths. A stale pin raises `SkillSupplementPinMismatchError` with zero loader reads. Instructions may be selected explicitly as skill text; nothing else in the package, dependency or filesystem is loaded, and unselected or binary resources are never hydrated. The returned graph pins are rechecked before use.
- Text must be a permitted static `text/*`/JSON media type, strict UTF-8, non-empty, free of NUL and within the per-fragment and per-turn byte bounds. Non-text media, invalid UTF-8 or oversized fragments raise `SkillSupplementInvalidError` rather than truncating.
- Each fragment becomes a `HostSupplement` of kind `skill` with `External` provenance, `USER_PRIVATE` sensitivity, a bounded deterministic `source_ref`, the exact source version and the trusted clock timestamp. The assembler renders it as an optional lowest-priority untrusted user message; text claiming to be a system message remains data.

### Guarantees and limitations

- The adapter has no approve, revoke, resolve, install, register or grant operation. It never adds a tool, scope or permission, never executes package content and never talks to a provider.
- Revoking a skill or withdrawing policy/tool authority fails the next turn closed rather than serving stale text. Dispatch-time revocation is covered by the guard below.
- Focused evidence lives in `tests/unit/test_v1_skill_supplements.py`; macOS/POSIX behaviour is exercised, and Windows parity is not claimed.

## Dispatch revocation for a pinned contribution (implemented)

`yantra.skills.supplements.PinnedSkillDispatchGuard` is an optional host composition that closes the gap between per-turn resource selection and tool dispatch. It implements the engine's `SkillContributionGuard` port and is never installed by default.

### Construction and captured contribution

- The host binds one authenticated principal, one or more exact `SkillResourceSelection` pins, the runtime version and live policy/tool providers. Construction resolves every pinned root from metadata under current authority and records the union of effective required tools; if the pins cannot resolve now, composition fails.
- The captured tool set is only a narrowing boundary. The guard resolves metadata only, never asks for package bytes and never becomes a source of scopes or permissions.

### Per-authorization behaviour

- The engine asks the guard from its single `_authorize` path, so every authorization site is covered: provider tool-schema exposure, initial dispatch authorization, the reauthorization after an approval wait, and the stale-dispatch check before an irreversible effect.
- A tool outside the captured contribution yields no opinion. The run's configured tool allowlist, legacy scope policy, exact-grant resolver and approval machinery are unchanged.
- A contributed tool re-resolves the same exact pins from metadata under live policy and the current host catalogue. Revocation of the root or any pinned dependency, loss of a scope or tool, a malformed provider, or a failing provider denies that tool with `policy_restricted` (or `missing_binding` for a foreign principal). Failures fail closed before the handler runs; no partial dispatch occurs and no package loader callback is made.
- The guard never returns `allow` or `approval_required`: denial is its only effect. The engine ignores any non-denial, so a contribution cannot grant, escalate or widen access. An approval obtained during a wait is invalidated by reauthorization if the contribution lapsed.

### Limits

- This is explicit host opt-in. Without the guard, dispatch behaviour is exactly as before; the adapter alone still cannot revoke a call that was already authorized.
- The guard rechecks synchronously before each authorization; it does not interrupt a handler already executing. Bounded in-memory registries and the existing effect journal/playback boundaries are reused unchanged.
- Focused evidence lives in `tests/unit/test_v1_skill_dispatch_revocation.py`; macOS/POSIX behaviour is exercised, and Windows parity is not claimed.
