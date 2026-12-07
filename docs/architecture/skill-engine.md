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

`yantra.skills` implements the package-input stage only: validated manifest parsing plus immutable binding of the declared instruction document and resources. Registry approval, dependency resolution, revocation and context compilation are not implemented here.

### Manifest

`parse_skill_manifest` accepts bounded JSON text/bytes or an in-memory mapping and returns a typed `SkillManifest`. YAML/TOML are not parsed; a YAML manifest must be converted to JSON before it reaches this seam, so no alternate grammar is trusted. Validation is strict:

- `schema_version` must be `"1"`; any other value is an explicit unsupported-schema error.
- Unknown fields fail the manifest. Approval, trust, grant and review fields are therefore unrepresentable; a package cannot self-assert review state.
- `skill_id`, semantic-numeric `version`, `runtime_compatibility`, `instructions` and `provenance` are required. `requires_tools`, `requested_scopes` and `dependencies` default to empty and are declarations only.
- `runtime_compatibility` is a bounded comparator list (`>=`, `<=`, `>`, `<`, `==`, `!=`; at most eight clauses) over a dotted runtime version. An unmet range raises an explicit incompatible-skill error.
- Dependencies must be exact numeric versions and are bounded in count; self-dependency and duplicate declarations are refused. Cross-package cycle detection and digest locking remain the registry's responsibility.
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
