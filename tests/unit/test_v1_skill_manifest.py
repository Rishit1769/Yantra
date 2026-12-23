"""Focused tests for bounded, immutable skill package input (dream_build.md §10.1-10.3).

Every package is built in memory or under a temporary directory. No registry,
network, credential, runtime integration or execution path is touched, and no
Windows parity evidence is claimed.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Iterator, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

import yantra.skills.package as package_module
from yantra import hostfs
from yantra.skills import (
    MANIFEST_DIGEST_SCHEMA,
    PACKAGE_DIGEST_SCHEMA,
    SCHEMA_VERSION,
    SkillDirectoryCapabilities,
    SkillManifest,
    SkillManifestInvalidError,
    SkillManifestUnsupportedError,
    SkillPackageIntegrityError,
    SkillPackageInvalidError,
    SkillPackageLimitExceededError,
    SkillPackageLimits,
    SkillPackageUnsupportedHostError,
    SkillRuntimeIncompatibleError,
    load_skill_package,
    manifest_digest,
    package_digest,
    parse_skill_manifest,
    read_skill_package_directory,
    require_safe_skill_path,
    skill_directory_capabilities,
    verify_skill_package,
)

INSTRUCTIONS = b"# Repository review\n\nRead the diff and report evidence.\n"
CHECKLIST = b"- [ ] tests pass\n- [ ] lint clean\n"
TEMPLATE = b"# Template\n\nUse bounded sections.\n"
INSTRUCTIONS_SHA = hashlib.sha256(INSTRUCTIONS).hexdigest()
CHECKLIST_SHA = hashlib.sha256(CHECKLIST).hexdigest()
TEMPLATE_SHA = hashlib.sha256(TEMPLATE).hexdigest()

EXECUTABLE_ELF = b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 56
SHEBANG_SCRIPT = b"#!/bin/sh\necho hello\n"


def _manifest_document(**overrides: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "skill_id": "repository-review",
        "version": "1.0.0",
        "runtime_compatibility": ">=1.0,<2",
        "instructions": "SKILL.md",
        "resources": [
            {
                "path": "checklist.md",
                "media_type": "text/markdown",
                "sha256": CHECKLIST_SHA,
                "size_bytes": len(CHECKLIST),
            }
        ],
        "requires_tools": ["workspace.read", "workspace.test"],
        "requested_scopes": ["workspace.read", "workspace.test"],
        "dependencies": [],
        "provenance": "local",
    }
    document.update(overrides)
    return document


def _manifest(**overrides: Any) -> SkillManifest:
    return parse_skill_manifest(_manifest_document(**overrides))


def _files() -> dict[str, bytes]:
    return {"SKILL.md": INSTRUCTIONS, "checklist.md": CHECKLIST}


def _write_package(root: Path, files: Mapping[str, bytes]) -> None:
    for relative, data in files.items():
        target = root.joinpath(*relative.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


# ---------------------------------------------------------------------------
# Manifest parsing and digest stability.
# ---------------------------------------------------------------------------


def test_manifest_is_typed_and_digested() -> None:
    manifest = _manifest()
    assert manifest.schema_version == SCHEMA_VERSION
    assert manifest.skill_id == "repository-review"
    assert manifest.version == "1.0.0"
    assert manifest.instructions == "SKILL.md"
    assert manifest.resources[0].sha256 == CHECKLIST_SHA
    assert manifest.requires_tools == ("workspace.read", "workspace.test")
    assert manifest.requested_scopes == ("workspace.read", "workspace.test")
    assert len(manifest.digest) == 64
    assert manifest.digest == manifest_digest(manifest)


def test_manifest_digest_is_stable_across_input_forms() -> None:
    document = _manifest_document()
    from_mapping = parse_skill_manifest(document)
    from_text = parse_skill_manifest(json.dumps(document, indent=2))
    from_bytes = parse_skill_manifest(json.dumps(document).encode("utf-8"))
    assert from_mapping.digest == from_text.digest == from_bytes.digest
    assert from_mapping == from_text == from_bytes
    # Reordering mapping keys cannot change the digest.
    reordered = dict(reversed(list(document.items())))
    assert parse_skill_manifest(reordered).digest == from_mapping.digest


def test_manifest_digest_covers_every_field() -> None:
    base = _manifest()
    assert _manifest(version="1.0.1").digest != base.digest
    assert _manifest(provenance="imported").digest != base.digest
    assert _manifest(requires_tools=["workspace.read"]).digest != base.digest
    assert _manifest(requested_scopes=["workspace.read"]).digest != base.digest
    assert _manifest(runtime_compatibility=">=1.0").digest != base.digest
    assert _manifest(instructions="OTHER.md").digest != base.digest


def test_manifest_rejects_unknown_and_self_asserted_state() -> None:
    for field, value in (
        ("approved", True),
        ("review_state", "approved"),
        ("trust", "trusted"),
        ("grants", ["email.send"]),
        ("permissions", ["mail:send"]),
        ("executable", "run.py"),
    ):
        with pytest.raises(SkillManifestInvalidError):
            _manifest(**{field: value})


def test_manifest_rejects_unsupported_schema() -> None:
    with pytest.raises(SkillManifestUnsupportedError):
        parse_skill_manifest(_manifest_document(schema_version="2"))
    with pytest.raises(SkillManifestInvalidError):
        parse_skill_manifest({"skill_id": "repository-review"})


def test_manifest_rejects_malformed_documents() -> None:
    for raw in (
        b"",
        b"not json",
        b"[1, 2, 3]",
        b'{"schema_version": "1", "schema_version": "1"}',
        '{"schema_version": "1"}',
        {"schema_version": "1", "skill_id": 7},
        {"schema_version": "1", "skill_id": "repository-review", 3: "x"},
        {"schema_version": "1", "skill_id": "UPPER", "version": "1.0.0"},
        {"schema_version": "1", "skill_id": "ok", "version": "1.0"},
        {"schema_version": "1", "skill_id": "ok", "version": "1.0.0"},
    ):
        with pytest.raises(SkillManifestInvalidError):
            parse_skill_manifest(raw)


def test_manifest_rejects_invalid_compatibility_ranges() -> None:
    for value in (
        "",
        ">=1.0,",
        "1.0",
        ">=1.0,||",
        "~=1.0",
        ">=1.0,<2,>1,<=3,!=1.5,==1.2,>1,<9,==1.0",
    ):
        with pytest.raises(SkillManifestInvalidError):
            _manifest(runtime_compatibility=value)


def test_manifest_rejects_unsafe_declared_paths() -> None:
    for path in (
        "/etc/passwd.md",
        "C:/skill.md",
        "\\\\server\\share.md",
        "a\\b.md",
        "a/../b.md",
        "./SKILL.md",
        "a//b.md",
        "a/",
        "dir/COM1.md",
        "NUL",
        "aux.md",
        "a.",
        "a ",
        "a:b",
        "a\x00b",
        "a" * 513,
        "/".join(["d"] * 17),
    ):
        with pytest.raises(SkillManifestInvalidError):
            require_safe_skill_path(path)
        with pytest.raises(SkillManifestInvalidError):
            _manifest(instructions=path)


def test_manifest_rejects_duplicate_and_executable_resources() -> None:
    with pytest.raises(SkillManifestInvalidError):
        _manifest(
            resources=[
                {
                    "path": "checklist.md",
                    "media_type": "text/markdown",
                    "sha256": CHECKLIST_SHA,
                },
                {
                    "path": "Checklist.md",
                    "media_type": "text/markdown",
                    "sha256": CHECKLIST_SHA,
                },
            ]
        )
    with pytest.raises(SkillManifestInvalidError):
        _manifest(
            resources=[{"path": "tool.py", "media_type": "text/x-python", "sha256": CHECKLIST_SHA}]
        )
    with pytest.raises(SkillManifestInvalidError):
        _manifest(
            resources=[
                {"path": "pkg.zip", "media_type": "application/zip", "sha256": CHECKLIST_SHA}
            ]
        )
    with pytest.raises(SkillManifestInvalidError):
        _manifest(
            resources=[{"path": "SKILL.md", "media_type": "text/markdown", "sha256": CHECKLIST_SHA}]
        )


def test_manifest_rejects_unbounded_or_unpinned_dependencies() -> None:
    with pytest.raises(SkillManifestInvalidError):
        _manifest(dependencies=[{"skill_id": "repository-review", "version": "1.0.0"}])
    with pytest.raises(SkillManifestInvalidError):
        _manifest(dependencies=[{"skill_id": "helper", "version": "^1.0"}])
    with pytest.raises(SkillManifestInvalidError):
        _manifest(
            dependencies=[
                {"skill_id": "helper", "version": "1.0.0"},
                {"skill_id": "helper", "version": "1.0.1"},
            ]
        )
    manifest = _manifest(
        dependencies=[{"skill_id": "helper", "version": "1.0.0", "sha256": CHECKLIST_SHA}]
    )
    assert manifest.dependencies[0].sha256 == CHECKLIST_SHA


def test_manifest_declares_requirements_without_granting() -> None:
    manifest = _manifest()
    assert manifest.requested_scopes == ("workspace.read", "workspace.test")
    assert not hasattr(manifest, "grants")
    assert not hasattr(manifest, "permissions")


# ---------------------------------------------------------------------------
# Package loading and immutable digest.
# ---------------------------------------------------------------------------


def test_package_binds_exact_instructions_and_resources() -> None:
    package = load_skill_package(_manifest(), _files(), runtime_version="1.4.0")
    assert package.instructions.path == "SKILL.md"
    assert package.instructions.content == INSTRUCTIONS
    assert package.instructions.sha256 == INSTRUCTIONS_SHA
    assert [resource.path for resource in package.resources] == ["checklist.md"]
    assert package.resources[0].content == CHECKLIST
    assert package.total_bytes == len(INSTRUCTIONS) + len(CHECKLIST)
    assert package.package_digest == package_digest(package)
    assert len(package.package_digest) == 64


def test_package_digest_is_stable_across_ordering_and_sources(tmp_path: Path) -> None:
    manifest = _manifest()
    forward = load_skill_package(manifest, _files(), runtime_version="1.0.0")
    reversed_files = dict(reversed(list(_files().items())))
    backward = load_skill_package(manifest, reversed_files, runtime_version="1.0.0")
    assert forward.package_digest == backward.package_digest

    _write_package(tmp_path, _files())
    from_directory = load_skill_package(manifest, tmp_path, runtime_version="1.0.0")
    assert from_directory.package_digest == forward.package_digest
    assert from_directory == forward


def test_package_digest_changes_with_exact_bytes() -> None:
    manifest = _manifest()
    original = load_skill_package(manifest, _files(), runtime_version="1.0.0")
    changed = dict(_files())
    changed["SKILL.md"] = INSTRUCTIONS + b"extra\n"
    altered = load_skill_package(manifest, changed, runtime_version="1.0.0")
    assert altered.package_digest != original.package_digest
    with pytest.raises(SkillPackageIntegrityError):
        load_skill_package(
            manifest,
            {"SKILL.md": INSTRUCTIONS, "checklist.md": CHECKLIST + b"x"},
            runtime_version="1.0.0",
        )

    other_manifest = parse_skill_manifest(
        _manifest_document(
            resources=[
                {
                    "path": "checklist.md",
                    "media_type": "text/plain",
                    "sha256": CHECKLIST_SHA,
                }
            ]
        )
    )
    other = load_skill_package(other_manifest, _files(), runtime_version="1.0.0")
    assert other.package_digest != original.package_digest


def test_verify_skill_package_requires_the_exact_digest() -> None:
    manifest = _manifest()
    package = load_skill_package(manifest, _files(), runtime_version="1.0.0")
    verified = verify_skill_package(
        manifest,
        _files(),
        runtime_version="1.0.0",
        expected_digest=package.package_digest,
    )
    assert verified.package_digest == package.package_digest
    with pytest.raises(SkillPackageIntegrityError):
        verify_skill_package(
            manifest,
            _files(),
            runtime_version="1.0.0",
            expected_digest="0" * 64,
        )
    with pytest.raises(SkillPackageInvalidError):
        verify_skill_package(
            manifest,
            _files(),
            runtime_version="1.0.0",
            expected_digest="not-a-digest",
        )


def test_tampered_manifest_object_is_refused() -> None:
    manifest = _manifest()
    tampered = replace(manifest, skill_id="other-skill")
    with pytest.raises(SkillManifestInvalidError):
        load_skill_package(tampered, _files(), runtime_version="1.0.0")


def test_incompatible_runtime_is_an_explicit_error() -> None:
    manifest = _manifest(runtime_compatibility=">=2.0,<3")
    with pytest.raises(SkillRuntimeIncompatibleError):
        load_skill_package(manifest, _files(), runtime_version="1.9.9")
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(_manifest(), _files(), runtime_version="latest")


# ---------------------------------------------------------------------------
# Unsafe file sets.
# ---------------------------------------------------------------------------


def test_undeclared_and_executable_files_are_refused() -> None:
    manifest = _manifest()
    extra = dict(_files())
    extra["notes.txt"] = b"undeclared\n"
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(manifest, extra, runtime_version="1.0.0")

    script = dict(_files())
    script["run.py"] = b"print('hello')\n"
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(manifest, script, runtime_version="1.0.0")

    disguised = dict(_files())
    disguised["notes.md"] = EXECUTABLE_ELF
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(manifest, disguised, runtime_version="1.0.0")

    shebang = dict(_files())
    shebang["notes.md"] = SHEBANG_SCRIPT
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(manifest, shebang, runtime_version="1.0.0")


def test_executable_instructions_are_refused() -> None:
    manifest = _manifest(instructions="SKILL.py", resources=[])
    files = {"SKILL.py": SHEBANG_SCRIPT}
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(manifest, files, runtime_version="1.0.0")


def test_duplicate_paths_are_refused_case_insensitively() -> None:
    manifest = _manifest()
    files = {"SKILL.md": INSTRUCTIONS, "checklist.md": CHECKLIST, "Checklist.md": CHECKLIST}
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(manifest, files, runtime_version="1.0.0")


def test_unsafe_mapping_paths_are_refused() -> None:
    manifest = _manifest()
    for path in ("../SKILL.md", "/SKILL.md", "a\\b.md", "C:/x.md"):
        files = {"SKILL.md": INSTRUCTIONS, "checklist.md": CHECKLIST, path: b"x"}
        with pytest.raises((SkillPackageInvalidError, SkillManifestInvalidError)):
            load_skill_package(manifest, files, runtime_version="1.0.0")


def test_absent_resource_and_digest_mismatch_are_integrity_failures() -> None:
    manifest = _manifest()
    with pytest.raises(SkillPackageIntegrityError):
        load_skill_package(manifest, {"SKILL.md": INSTRUCTIONS}, runtime_version="1.0.0")
    with pytest.raises(SkillPackageIntegrityError):
        load_skill_package(
            manifest,
            {"SKILL.md": INSTRUCTIONS, "checklist.md": CHECKLIST + b"x"},
            runtime_version="1.0.0",
        )
    declared_size = _manifest(
        resources=[
            {
                "path": "checklist.md",
                "media_type": "text/markdown",
                "sha256": CHECKLIST_SHA,
                "size_bytes": len(CHECKLIST) + 1,
            }
        ]
    )
    with pytest.raises(SkillPackageIntegrityError):
        load_skill_package(declared_size, _files(), runtime_version="1.0.0")


def test_instructions_must_be_bounded_utf8_text() -> None:
    manifest = _manifest()
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(
            manifest,
            {"SKILL.md": b"\xff\xfe\x00bad", "checklist.md": CHECKLIST},
            runtime_version="1.0.0",
        )
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(
            manifest,
            {"SKILL.md": b"", "checklist.md": CHECKLIST},
            runtime_version="1.0.0",
        )


# ---------------------------------------------------------------------------
# Bounds.
# ---------------------------------------------------------------------------


def test_package_bounds_are_enforced() -> None:
    manifest = _manifest(resources=[])
    with pytest.raises(SkillPackageLimitExceededError):
        load_skill_package(
            manifest,
            {"SKILL.md": INSTRUCTIONS},
            runtime_version="1.0.0",
            limits=SkillPackageLimits(
                max_file_bytes=8,
                max_total_bytes=8,
                max_instructions_bytes=8,
            ),
        )
    with pytest.raises(SkillPackageLimitExceededError):
        load_skill_package(
            manifest,
            {"SKILL.md": INSTRUCTIONS, "notes.md": TEMPLATE},
            runtime_version="1.0.0",
            limits=SkillPackageLimits(max_files=1),
        )
    with pytest.raises(SkillPackageLimitExceededError):
        load_skill_package(
            _manifest(),
            _files(),
            runtime_version="1.0.0",
            limits=SkillPackageLimits(max_resources=0),
        )


def test_limits_reject_out_of_range_values() -> None:
    for kwargs in ({"max_files": 0}, {"max_files": 10_000}):
        with pytest.raises(SkillPackageLimitExceededError):
            SkillPackageLimits(**kwargs)
    for kwargs in (
        {"max_total_bytes": 1024, "max_file_bytes": 2048},
        {"max_instructions_bytes": 4096, "max_file_bytes": 1024},
    ):
        with pytest.raises(SkillPackageInvalidError):
            SkillPackageLimits(**kwargs)


def test_manifest_byte_bound_is_enforced() -> None:
    document = _manifest_document()
    with pytest.raises(SkillManifestInvalidError):
        parse_skill_manifest(json.dumps(document), max_bytes=8)
    with pytest.raises(SkillManifestInvalidError):
        parse_skill_manifest(json.dumps(document), max_bytes=2 * 1024 * 1024)


def test_directory_reads_are_bounded(tmp_path: Path) -> None:
    _write_package(tmp_path, _files())
    with pytest.raises(SkillPackageLimitExceededError):
        read_skill_package_directory(tmp_path, limits=SkillPackageLimits(max_files=1))
    assert read_skill_package_directory(tmp_path) == _files()


def test_directory_reader_refuses_executable_content(tmp_path: Path) -> None:
    _write_package(tmp_path, _files())
    (tmp_path / "tool.py").write_bytes(b"print('hello')\n")
    with pytest.raises(SkillPackageInvalidError):
        read_skill_package_directory(tmp_path)


# ---------------------------------------------------------------------------
# Filesystem link and device rejection (POSIX primitives only).
# ---------------------------------------------------------------------------


needs_posix_links = pytest.mark.skipif(
    os.name != "posix" or not hasattr(os, "symlink"),
    reason="POSIX symlink primitives are required",
)


@needs_posix_links
def test_symlinked_root_and_member_are_refused(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    _write_package(real, _files())
    linked = tmp_path / "linked"
    linked.symlink_to(real, target_is_directory=True)
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(_manifest(), linked, runtime_version="1.0.0")

    (real / "escape.md").symlink_to(real / "checklist.md")
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(_manifest(), real, runtime_version="1.0.0")


@needs_posix_links
def test_symbolic_link_member_is_refused(tmp_path: Path) -> None:
    (tmp_path / "secrets").write_bytes(b"outside\n")
    _write_package(tmp_path, _files())
    (tmp_path / "alias.md").symlink_to(tmp_path / "secrets")
    with pytest.raises(SkillPackageInvalidError):
        read_skill_package_directory(tmp_path)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX FIFO primitive is required")
def test_device_or_fifo_member_is_refused(tmp_path: Path) -> None:
    _write_package(tmp_path, _files())
    os.mkfifo(tmp_path / "pipe.md")
    with pytest.raises(SkillPackageInvalidError):
        read_skill_package_directory(tmp_path)


def test_nested_resources_and_missing_directory(tmp_path: Path) -> None:
    resources = [
        {"path": "references/template.md", "media_type": "text/markdown", "sha256": TEMPLATE_SHA}
    ]
    manifest = _manifest(resources=resources)
    files = {"SKILL.md": INSTRUCTIONS, "references/template.md": TEMPLATE}
    package = load_skill_package(manifest, files, runtime_version="1.0.0")
    assert package.resources[0].path == "references/template.md"
    _write_package(tmp_path, files)
    assert load_skill_package(manifest, tmp_path, runtime_version="1.0.0").package_digest == (
        package.package_digest
    )
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(manifest, tmp_path / "absent", runtime_version="1.0.0")


def test_digest_domain_separators_are_published() -> None:
    assert MANIFEST_DIGEST_SCHEMA == "skill.manifest/1"
    assert PACKAGE_DIGEST_SCHEMA == "skill.package/1"


# ---------------------------------------------------------------------------
# Pinned traversal: streaming cap, substitution races and fail-closed hosts.
# ---------------------------------------------------------------------------


class _CountingScan:
    """Context-manager wrapper that records each streamed entry."""

    def __init__(self, descriptor: int, seen: list[str]) -> None:
        self._inner = hostfs.scandir(descriptor)
        self._seen = seen

    def __enter__(self) -> _CountingScan:
        return self

    def __exit__(self, *exc_info: object) -> bool:
        self._inner.close()
        return False

    def __iter__(self) -> Iterator[os.DirEntry[str]]:
        for entry in self._inner:
            self._seen.append(entry.name)
            yield entry


def test_entry_cap_bounds_actual_consumption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for index in range(200):
        (tmp_path / f"entry-{index:03}.md").write_bytes(b"x")
    streamed: list[str] = []

    def counting_scandir(descriptor: int) -> _CountingScan:
        return _CountingScan(descriptor, streamed)

    monkeypatch.setattr(package_module, "_scandir", counting_scandir)
    limits = SkillPackageLimits(max_files=2)
    budget = 2 * 8 + 64
    with pytest.raises(SkillPackageLimitExceededError):
        read_skill_package_directory(tmp_path, limits=limits)
    assert 0 < len(streamed) <= budget + 1
    assert len(streamed) < 200


@needs_posix_links
def test_intermediate_directory_substitution_is_never_followed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "package"
    root.mkdir()
    (root / "SKILL.md").write_bytes(INSTRUCTIONS)
    nested = root / "nested"
    nested.mkdir()
    (nested / "inner.md").write_bytes(b"inner\n")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.md").write_bytes(b"OUTSIDE-SECRET\n")

    real_stat = package_module._stat
    swapped: list[bool] = []

    def substituting_stat(
        name: str, *, dir_fd: int | None = None, follow_symlinks: bool = True
    ) -> os.stat_result:
        observed = real_stat(name, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        if name == "nested" and not swapped:
            swapped.append(True)
            nested.rename(root / "nested-original")
            (root / "nested").symlink_to(outside, target_is_directory=True)
        return observed

    monkeypatch.setattr(package_module, "_stat", substituting_stat)
    with pytest.raises(SkillPackageInvalidError) as caught:
        read_skill_package_directory(root)
    assert swapped
    assert "OUTSIDE-SECRET" not in str(caught.value)


@pytest.mark.skipif(
    not hasattr(os, "mkfifo") or not hasattr(os, "O_NONBLOCK"),
    reason="POSIX FIFO and O_NONBLOCK primitives are required",
)
def test_file_substituted_with_fifo_is_refused_without_blocking(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "SKILL.md").write_bytes(INSTRUCTIONS)
    real_stat = package_module._stat
    swapped: list[bool] = []

    def substituting_stat(
        name: str, *, dir_fd: int | None = None, follow_symlinks: bool = True
    ) -> os.stat_result:
        observed = real_stat(name, dir_fd=dir_fd, follow_symlinks=follow_symlinks)
        if name == "SKILL.md" and not swapped:
            swapped.append(True)
            (tmp_path / "SKILL.md").unlink()
            os.mkfifo(tmp_path / "SKILL.md")
        return observed

    monkeypatch.setattr(package_module, "_stat", substituting_stat)
    with pytest.raises(SkillPackageInvalidError):
        read_skill_package_directory(tmp_path)
    assert swapped


def test_host_without_pinned_traversal_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_package(tmp_path, _files())
    monkeypatch.setattr(
        package_module,
        "skill_directory_capabilities",
        lambda: SkillDirectoryCapabilities(
            dir_relative=False, no_follow=True, descriptor_scan=True
        ),
    )
    with pytest.raises(SkillPackageUnsupportedHostError):
        read_skill_package_directory(tmp_path)
    # The immutable in-memory mapping does not depend on host traversal.
    package = load_skill_package(_manifest(), _files(), runtime_version="1.0.0")
    assert package.instructions.content == INSTRUCTIONS


@pytest.mark.skipif(os.name != "posix", reason="POSIX pinned traversal primitives")
def test_pinned_traversal_capabilities_are_complete_on_posix() -> None:
    capabilities = skill_directory_capabilities()
    assert capabilities.complete
    assert capabilities.dir_relative
    assert capabilities.no_follow
    assert capabilities.descriptor_scan
