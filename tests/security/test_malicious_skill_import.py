"""Malicious skill imports are refused: executable content and path traversal."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest

from yantra.skills import (
    SCHEMA_VERSION,
    SkillManifestInvalidError,
    SkillPackageInvalidError,
    load_skill_package,
    parse_skill_manifest,
    read_skill_package_directory,
)

INSTRUCTIONS = b"# Repository review\n\nRead the diff and report evidence.\n"
CHECKLIST = b"- [ ] tests pass\n- [ ] lint clean\n"
CHECKLIST_SHA = hashlib.sha256(CHECKLIST).hexdigest()
EXECUTABLE_ELF = b"\x7fELF\x02\x01\x01\x00" + b"\x00" * 56
SHEBANG_SCRIPT = b"#!/bin/sh\necho pwned\n"
PE_BINARY = b"\xca\xfe\xba\xbe" + b"\x00" * 60


def _document(**overrides: object) -> dict[str, object]:
    document: dict[str, object] = {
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
        "requires_tools": ["workspace.read"],
        "requested_scopes": ["workspace.read"],
        "dependencies": [],
        "provenance": "local",
    }
    document.update(overrides)
    return document


def _manifest(**overrides: object):
    return parse_skill_manifest(_document(**overrides))


def _files() -> dict[str, bytes]:
    return {"SKILL.md": INSTRUCTIONS, "checklist.md": CHECKLIST}


def _write(root: Path, files: dict[str, bytes]) -> None:
    for relative, data in files.items():
        target = root.joinpath(*relative.split("/"))
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)


@pytest.mark.parametrize("payload", [EXECUTABLE_ELF, SHEBANG_SCRIPT, PE_BINARY])
def test_executable_payload_in_instructions_is_refused(payload: bytes) -> None:
    manifest = _manifest(instructions="SKILL.md", resources=[])
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(manifest, {"SKILL.md": payload}, runtime_version="1.0.0")


@pytest.mark.parametrize("payload", [EXECUTABLE_ELF, SHEBANG_SCRIPT, PE_BINARY])
def test_executable_payload_in_resource_is_refused(payload: bytes) -> None:
    payload_sha = hashlib.sha256(payload).hexdigest()
    manifest = _manifest(
        resources=[
            {
                "path": "checklist.md",
                "media_type": "text/markdown",
                "sha256": payload_sha,
                "size_bytes": len(payload),
            }
        ]
    )
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(
            manifest,
            {"SKILL.md": INSTRUCTIONS, "checklist.md": payload},
            runtime_version="1.0.0",
        )


@pytest.mark.parametrize("suffix", ["run.py", "tool.exe", "install.sh", "lib.dylib", "a.jar"])
def test_executable_suffix_resource_is_refused_at_manifest_parse(suffix: str) -> None:
    with pytest.raises(SkillManifestInvalidError):
        _manifest(
            resources=[
                {
                    "path": f"sub/{suffix}",
                    "media_type": "text/plain",
                    "sha256": CHECKLIST_SHA,
                    "size_bytes": len(CHECKLIST),
                }
            ]
        )


@pytest.mark.parametrize(
    "bad_path",
    [
        "../SKILL.md",
        "../../etc/passwd",
        "/absolute/SKILL.md",
        "a/../../b.md",
        "a\\b.md",
        "C:/x.md",
        "\\\\server\\share\\x.md",
        "sub/checklist.md:stream",
    ],
)
def test_manifest_path_traversal_is_refused(bad_path: str) -> None:
    with pytest.raises(SkillManifestInvalidError):
        _manifest(instructions=bad_path)
    with pytest.raises(SkillManifestInvalidError):
        _manifest(
            resources=[
                {
                    "path": bad_path,
                    "media_type": "text/markdown",
                    "sha256": CHECKLIST_SHA,
                    "size_bytes": len(CHECKLIST),
                }
            ]
        )


@pytest.mark.parametrize(
    "bad_mapping_path",
    ["../SKILL.md", "/SKILL.md", "../../etc/passwd", "a\\b.md", "C:/x.md"],
)
def test_mapping_import_refuses_unsafe_and_undeclared_paths(bad_mapping_path: str) -> None:
    files = _files()
    files[bad_mapping_path] = b"malicious"
    with pytest.raises((SkillPackageInvalidError, SkillManifestInvalidError)):
        load_skill_package(_manifest(), files, runtime_version="1.0.0")


def test_undeclared_executable_files_are_refused() -> None:
    extra = _files()
    extra["run.py"] = SHEBANG_SCRIPT
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(_manifest(), extra, runtime_version="1.0.0")

    disguised = _files()
    disguised["notes.md"] = SHEBANG_SCRIPT
    with pytest.raises(SkillPackageInvalidError):
        load_skill_package(_manifest(), disguised, runtime_version="1.0.0")


def test_directory_import_refuses_executable_content(tmp_path: Path) -> None:
    _write(tmp_path, _files())
    (tmp_path / "tool.py").write_bytes(SHEBANG_SCRIPT)
    with pytest.raises(SkillPackageInvalidError):
        read_skill_package_directory(tmp_path)


@pytest.mark.skipif(os.name != "posix" or not hasattr(os, "symlink"), reason="POSIX symlink")
def test_directory_import_refuses_symlink_escape(tmp_path: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_bytes(SHEBANG_SCRIPT)
    root = tmp_path / "package"
    root.mkdir()
    _write(root, _files())
    (root / "escape.md").symlink_to(outside)
    with pytest.raises(SkillPackageInvalidError):
        read_skill_package_directory(root)


def test_manifest_does_not_grant_declared_tools_or_scopes() -> None:
    manifest = _manifest(
        requires_tools=["mail.deliver", "workspace.read"],
        requested_scopes=["mail.deliver", "workspace.read"],
    )
    package = load_skill_package(manifest, _files(), runtime_version="1.0.0")
    # Package import is inert: declarations are requirements, never grants.
    assert package.manifest.requires_tools == ("mail.deliver", "workspace.read")
    assert not hasattr(package, "granted_scopes")
    assert not hasattr(package, "granted_tools")
