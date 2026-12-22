#!/usr/bin/env python3
"""Generate offline release supply-chain inventory from uv.lock and artifacts.

Outputs written to ``--out`` (no network access, no signing):

- ``sbom.cdx.json``: CycloneDX 1.5 JSON SBOM from ``uv.lock`` components.
- ``licenses.json``: license inventory from installed distribution metadata in
  the current environment, with missing licenses marked ``UNKNOWN``.
- ``SHA256SUMS``: SHA-256 checksums for the built release artifacts.
- ``provenance.json``: build inputs, git commit/dirty state, tool versions and
  known non-reproducible elements.

This script does not sign, publish or attest anything; provenance is recorded
and non-reproducible elements are listed honestly.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.metadata
import json
import platform
import re
import shutil
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

REPO_ROOT = Path(__file__).resolve().parents[1]
KNOWN_NON_REPRODUCIBLE = [
    "archive timestamps and gzip header metadata unless SOURCE_DATE_EPOCH is honored",
    "zip/tar member ordering and compression output from the local backend/zlib",
    "build backend, hatchling and Python patch versions present in the build environment",
    "installed dependency resolution if an installer ignores uv.lock pins",
]
BUILD_INPUT_CANDIDATES = (
    "pyproject.toml",
    "uv.lock",
    "src/yantra/_version.py",
    "README.md",
    "LICENSE",
)


class ReleaseInventoryError(Exception):
    """Release inventory could not be generated from the supplied inputs."""


MetadataRecord = tuple[str, str, Any]


@dataclass(frozen=True)
class LockArtifact:
    name: str
    version: str
    hashes: tuple[str, ...]


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def normalize_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def pypi_purl(name: str, version: str) -> str:
    return f"pkg:pypi/{quote(normalize_name(name), safe='-')}@{quote(version, safe='.+!')}"


def _hashes_from_lock_entry(entry: Mapping[str, Any]) -> tuple[str, ...]:
    hashes: list[str] = []
    for key in ("sdist", "wheel"):
        part = entry.get(key)
        if isinstance(part, Mapping):
            _append_hash(hashes, part.get("hash"))
    wheels = entry.get("wheels")
    if isinstance(wheels, list):
        for wheel in wheels:
            if isinstance(wheel, Mapping):
                _append_hash(hashes, wheel.get("hash"))
    return tuple(sorted(set(hashes)))


def _append_hash(hashes: list[str], value: object) -> None:
    if not isinstance(value, str) or not value.startswith("sha256:"):
        return
    digest = value.split(":", 1)[1].strip().lower()
    if len(digest) == 64 and all(char in "0123456789abcdef" for char in digest):
        hashes.append(digest)


def load_lock_packages(lock_path: Path) -> list[LockArtifact]:
    """Parse uv.lock and return unique locked components with SHA-256 hashes."""
    try:
        data = tomllib.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ReleaseInventoryError(f"cannot read lockfile: {lock_path}") from exc
    packages_any: Any = data.get("package")
    if not isinstance(packages_any, list):
        raise ReleaseInventoryError("lockfile has no [[package]] entries")
    packages: list[Any] = packages_any
    components: dict[tuple[str, str], LockArtifact] = {}
    for raw_entry in packages:
        if not isinstance(raw_entry, dict):
            continue
        entry: dict[str, Any] = raw_entry
        name = entry.get("name")
        version = entry.get("version")
        if not isinstance(name, str) or not isinstance(version, str):
            continue
        key = (normalize_name(name), version)
        hashes = _hashes_from_lock_entry(entry)
        if key in components:
            merged = tuple(sorted(set(components[key].hashes) | set(hashes)))
            components[key] = LockArtifact(
                name=components[key].name, version=version, hashes=merged
            )
        else:
            components[key] = LockArtifact(name=name, version=version, hashes=hashes)
    return [components[key] for key in sorted(components)]


def build_cyclonedx(
    packages: list[LockArtifact], *, project_name: str, project_version: str
) -> dict[str, Any]:
    components: list[dict[str, Any]] = []
    for package in packages:
        component: dict[str, Any] = {
            "type": "library",
            "bom-ref": f"{normalize_name(package.name)}@{package.version}",
            "name": package.name,
            "version": package.version,
            "purl": pypi_purl(package.name, package.version),
        }
        if package.hashes:
            component["hashes"] = [
                {"alg": "SHA-256", "content": digest} for digest in package.hashes
            ]
        else:
            component["properties"] = [{"name": "yantra:lockfile-hashes", "value": "unavailable"}]
        components.append(component)
    return {
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "version": 1,
        "metadata": {
            "tools": {
                "components": [
                    {
                        "type": "application",
                        "name": "yantra-generate-release-inventory",
                        "version": "1",
                    }
                ]
            },
            "component": {
                "type": "application",
                "bom-ref": f"{normalize_name(project_name)}@{project_version}",
                "name": project_name,
                "version": project_version,
                "purl": pypi_purl(project_name, project_version),
            },
        },
        "components": components,
    }


def _license_from_metadata(metadata: Any) -> tuple[str, str]:
    expression = (metadata.get("License-Expression") or "").strip()
    if expression:
        return expression, "license-expression"
    classifiers: list[str] = []
    get_all = getattr(metadata, "get_all", None)
    if callable(get_all):
        raw_classifiers = get_all("Classifier")
        if isinstance(raw_classifiers, list):
            classifiers = [str(item) for item in raw_classifiers]
    else:
        single = metadata.get("Classifier")
        if isinstance(single, str):
            classifiers = [single]
    for classifier in classifiers:
        if classifier.startswith("License ::"):
            return classifier.rsplit("::", 1)[-1].strip(), "classifier"
    raw = (metadata.get("License") or "").strip()
    if raw and raw.upper() not in {"UNKNOWN", "NONE"} and len(raw) <= 200:
        return raw.splitlines()[0].strip(), "license-field"
    return "UNKNOWN", "unknown"


def license_inventory_from_records(records: Iterable[MetadataRecord]) -> dict[str, Any]:
    packages: dict[tuple[str, str], dict[str, Any]] = {}
    for name, version, metadata in records:
        license_value, source = _license_from_metadata(metadata)
        entry = {
            "name": name,
            "version": version,
            "license": license_value,
            "license_source": source,
            "known": source != "unknown",
        }
        packages[(normalize_name(name), version)] = entry
    ordered = [packages[key] for key in sorted(packages)]
    return {
        "source": "installed distribution metadata in the current environment",
        "python": platform.python_version(),
        "packages": ordered,
        "unknown_count": sum(1 for entry in ordered if not entry["known"]),
    }


def collect_current_environment_records() -> list[MetadataRecord]:
    records: list[MetadataRecord] = []
    for distribution in importlib.metadata.distributions():
        metadata: Any = distribution.metadata
        name_value = metadata.get("Name")
        version_value = metadata.get("Version")
        name = name_value if isinstance(name_value, str) and name_value else distribution.name
        version = version_value if isinstance(version_value, str) and version_value else "UNKNOWN"
        records.append((name or "UNKNOWN", version, metadata))
    return records


def find_artifacts(dist_dir: Path) -> list[Path]:
    if not dist_dir.is_dir():
        raise ReleaseInventoryError(f"artifact directory does not exist: {dist_dir}")
    artifacts = sorted(
        path for name in ("yantra-*.whl", "yantra-*.tar.gz") for path in dist_dir.glob(name)
    )
    unique = sorted({path.resolve() for path in artifacts if path.is_file()})
    if not unique:
        raise ReleaseInventoryError("no wheel or sdist artifacts found")
    return unique


def write_checksums(artifacts: list[Path], out_dir: Path) -> Path:
    checksum_path = out_dir / "SHA256SUMS"
    lines = [
        f"{sha256_file(path)}  {path.name}" for path in sorted(artifacts, key=lambda p: p.name)
    ]
    checksum_path.write_text("\n".join(lines) + "\n", encoding="ascii", newline="\n")
    return checksum_path


def _git(repo_root: Path, args: list[str]) -> str | None:
    try:
        completed = subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout


def _uv_version() -> str:
    uv = shutil.which("uv")
    if uv is None:
        return "unavailable"
    try:
        completed = subprocess.run([uv, "--version"], capture_output=True, text=True, check=False)
    except OSError:
        return "unavailable"
    return completed.stdout.strip() if completed.returncode == 0 else "unavailable"


def collect_provenance(
    repo_root: Path,
    artifacts: list[Path],
    *,
    commit: str | None = None,
    dirty: bool | None = None,
    python_version: str | None = None,
    uv_version: str | None = None,
) -> dict[str, Any]:
    detected_commit = _git(repo_root, ["rev-parse", "HEAD"])
    if commit is None:
        commit = detected_commit.strip() if detected_commit else "unknown"
        commit_available = bool(detected_commit)
    else:
        commit_available = True
    if dirty is None:
        status = _git(repo_root, ["status", "--porcelain"])
        dirty = bool(status.strip()) if status is not None else True
        dirty_known = status is not None
    else:
        dirty_known = True
    inputs: list[dict[str, Any]] = []
    for relative in BUILD_INPUT_CANDIDATES:
        path = repo_root / relative
        if path.is_file():
            inputs.append(
                {
                    "path": relative,
                    "sha256": sha256_file(path),
                    "size": path.stat().st_size,
                }
            )
    return {
        "schema": "yantra-release-provenance-v1",
        "commit": commit,
        "commit_available": commit_available,
        "dirty": bool(dirty),
        "dirty_known": dirty_known,
        "python": python_version if python_version is not None else platform.python_version(),
        "platform": {
            "system": platform.system(),
            "machine": platform.machine(),
            "release": platform.release(),
        },
        "uv": uv_version if uv_version is not None else _uv_version(),
        "build_inputs": inputs,
        "artifacts": [
            {
                "name": path.name,
                "sha256": sha256_file(path),
                "size": path.stat().st_size,
            }
            for path in sorted(artifacts, key=lambda p: p.name)
        ],
        "locked_dependencies": "uv.lock",
        "known_non_reproducible": list(KNOWN_NON_REPRODUCIBLE),
        "signed": False,
        "signing": "not performed",
        "network_used": False,
    }


def generate_inventory(
    *,
    repo_root: Path,
    dist_dir: Path,
    lock_path: Path,
    out_dir: Path,
    license_records: Iterable[MetadataRecord] | None = None,
    project_name: str = "yantra",
) -> dict[str, Any]:
    """Write SBOM, license inventory, checksums and provenance into ``out_dir``."""
    packages = load_lock_packages(lock_path)
    artifacts = find_artifacts(dist_dir)
    version = _project_version(repo_root)
    out_dir.mkdir(parents=True, exist_ok=True)

    sbom = build_cyclonedx(packages, project_name=project_name, project_version=version)
    sbom_path = out_dir / "sbom.cdx.json"
    sbom_path.write_text(json.dumps(sbom, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    records = (
        list(license_records)
        if license_records is not None
        else (collect_current_environment_records())
    )
    licenses = license_inventory_from_records(records)
    licenses_path = out_dir / "licenses.json"
    licenses_path.write_text(
        json.dumps(licenses, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )

    checksum_path = write_checksums(artifacts, out_dir)
    provenance = collect_provenance(repo_root, artifacts)
    provenance_path = out_dir / "provenance.json"
    provenance_path.write_text(
        json.dumps(provenance, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )
    return {
        "outputs": {
            "sbom": str(sbom_path),
            "licenses": str(licenses_path),
            "checksums": str(checksum_path),
            "provenance": str(provenance_path),
        },
        "components": len(packages),
        "artifacts": [path.name for path in artifacts],
        "unknown_licenses": licenses["unknown_count"],
        "signed": False,
    }


def _project_version(repo_root: Path) -> str:
    namespace: dict[str, object] = {}
    version_path = repo_root / "src" / "yantra" / "_version.py"
    try:
        exec(version_path.read_text(encoding="utf-8"), namespace)
    except OSError as exc:
        raise ReleaseInventoryError(f"cannot read version file: {version_path}") from exc
    value = namespace.get("__version__")
    if not isinstance(value, str) or not value:
        raise ReleaseInventoryError("could not determine project version")
    return value


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dist", type=Path, default=Path("dist"), help="artifact directory")
    parser.add_argument("--lock", type=Path, default=REPO_ROOT / "uv.lock", help="uv lockfile path")
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("build") / "release-inventory",
        help="output directory",
    )
    parser.add_argument("--repo", type=Path, default=REPO_ROOT, help="repository root")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        summary = generate_inventory(
            repo_root=args.repo.resolve(),
            dist_dir=args.dist,
            lock_path=args.lock,
            out_dir=args.out,
        )
    except (ReleaseInventoryError, OSError) as exc:
        print(f"Release inventory generation failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
