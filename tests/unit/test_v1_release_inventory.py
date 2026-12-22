from __future__ import annotations

import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
_HASH_A = "a" * 64
_HASH_B = "b" * 64
_HASH_C = "c" * 64
LOCK_TEXT = (
    """version = 1
revision = 5
requires-python = ">=3.12"

[[package]]
name = "yantra"
version = "0.2.0"
source = { editable = "." }

[[package]]
name = "HTTPX"
version = "0.28.1"
source = { registry = "https://pypi.org/simple" }
sdist = { url = "https://x/httpx.tar.gz", hash = "sha256:HASH_A", size = 10 }
wheels = [
    { url = "https://x/httpx.whl", hash = "sha256:HASH_B", size = 5 },
]

[[package]]
name = "typing_extensions"
version = "4.12.2"
source = { registry = "https://pypi.org/simple" }
wheels = [
    { url = "https://x/te.whl", hash = "sha256:HASH_C", size = 5 },
]
""".replace("HASH_A", _HASH_A)
    .replace("HASH_B", _HASH_B)
    .replace("HASH_C", _HASH_C)
)


def _load_script(name: str) -> ModuleType:
    path = REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(f"yantra_script_{name}", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def inventory_module() -> ModuleType:
    return _load_script("generate_release_inventory")


@pytest.fixture(scope="module")
def clean_install_module() -> ModuleType:
    return _load_script("verify_clean_install")


def _write_lock(path: Path) -> None:
    path.write_text(LOCK_TEXT, encoding="utf-8")


def test_clean_install_argument_parsing_and_platform_paths(
    clean_install_module: ModuleType, tmp_path: Path
) -> None:
    empty = clean_install_module.parse_args([])
    assert empty.dist is None
    supplied = clean_install_module.parse_args(["--dist", str(tmp_path)])
    assert supplied.dist == tmp_path

    venv_dir = tmp_path / "venv"
    assert clean_install_module.venv_python_path(venv_dir, platform_name="win32") == (
        venv_dir / "Scripts" / "python.exe"
    )
    assert clean_install_module.venv_python_path(venv_dir, platform_name="darwin") == (
        venv_dir / "bin" / "python"
    )
    assert clean_install_module.console_script_path(venv_dir, platform_name="win32") == (
        venv_dir / "Scripts" / "yantra.exe"
    )
    assert clean_install_module.console_script_path(venv_dir, platform_name="linux") == (
        venv_dir / "bin" / "yantra"
    )


def test_clean_install_secret_detection_does_not_echo_values(
    clean_install_module: ModuleType,
) -> None:
    env = {"SAMPLE_API_KEY": "super-secret-value", "SHORT_KEY": "abc"}
    assert clean_install_module._contains_secret("ok super-secret-value", env)
    assert not clean_install_module._contains_secret("abc only", env)
    assert not clean_install_module._contains_secret("nothing here", env)


def test_lock_parsing_and_cyclonedx_components(
    inventory_module: ModuleType, tmp_path: Path
) -> None:
    lock_path = tmp_path / "uv.lock"
    _write_lock(lock_path)
    packages = inventory_module.load_lock_packages(lock_path)

    assert [package.name for package in packages] == ["HTTPX", "typing_extensions", "yantra"]
    httpx = packages[0]
    assert httpx.version == "0.28.1"
    assert httpx.hashes == ("a" * 64, "b" * 64)
    assert packages[1].hashes == ("c" * 64,)
    assert packages[2].hashes == ()

    sbom = inventory_module.build_cyclonedx(
        packages, project_name="yantra", project_version="0.2.0"
    )
    assert sbom["bomFormat"] == "CycloneDX"
    assert sbom["specVersion"] == "1.5"
    assert sbom["metadata"]["component"]["purl"] == "pkg:pypi/yantra@0.2.0"
    components = {component["name"]: component for component in sbom["components"]}
    assert components["HTTPX"]["purl"] == "pkg:pypi/httpx@0.28.1"
    assert components["typing_extensions"]["purl"] == "pkg:pypi/typing-extensions@4.12.2"
    assert components["HTTPX"]["hashes"] == [
        {"alg": "SHA-256", "content": "a" * 64},
        {"alg": "SHA-256", "content": "b" * 64},
    ]
    assert components["yantra"]["properties"] == [
        {"name": "yantra:lockfile-hashes", "value": "unavailable"}
    ]


def test_license_inventory_marks_unknown_explicitly(inventory_module: ModuleType) -> None:
    records = [
        ("yantra", "0.2.0", {"License-Expression": "Apache-2.0"}),
        ("httpx", "0.28.1", {"License": "BSD-3-Clause"}),
        ("mystery", "1.0.0", {"License": "UNKNOWN"}),
        ("yantra", "0.2.0", {"License-Expression": "Apache-2.0"}),
    ]
    inventory = inventory_module.license_inventory_from_records(records)
    by_name = {entry["name"]: entry for entry in inventory["packages"]}
    assert inventory["unknown_count"] == 1
    assert by_name["yantra"]["license"] == "Apache-2.0"
    assert by_name["yantra"]["known"] is True
    assert by_name["httpx"]["license_source"] == "license-field"
    assert by_name["mystery"]["license"] == "UNKNOWN"
    assert by_name["mystery"]["known"] is False
    assert by_name["mystery"]["license_source"] == "unknown"


def test_generate_inventory_writes_all_outputs_offline(
    inventory_module: ModuleType, tmp_path: Path
) -> None:
    repo_root = tmp_path / "repo"
    (repo_root / "src" / "yantra").mkdir(parents=True)
    (repo_root / "src" / "yantra" / "_version.py").write_text(
        '__version__ = "0.2.0"\n', encoding="utf-8"
    )
    (repo_root / "pyproject.toml").write_text("[project]\nname = 'yantra'\n", encoding="utf-8")
    _write_lock(repo_root / "uv.lock")

    dist_dir = tmp_path / "dist"
    dist_dir.mkdir()
    wheel = dist_dir / "yantra-0.2.0-py3-none-any.whl"
    sdist = dist_dir / "yantra-0.2.0.tar.gz"
    wheel.write_bytes(b"wheel-bytes")
    sdist.write_bytes(b"sdist-bytes")
    out_dir = tmp_path / "out"

    summary = inventory_module.generate_inventory(
        repo_root=repo_root,
        dist_dir=dist_dir,
        lock_path=repo_root / "uv.lock",
        out_dir=out_dir,
        license_records=[("yantra", "0.2.0", {"License-Expression": "Apache-2.0"})],
    )

    assert summary["components"] == 3
    assert summary["signed"] is False
    assert summary["unknown_licenses"] == 0
    for name in ("sbom.cdx.json", "licenses.json", "SHA256SUMS", "provenance.json"):
        assert (out_dir / name).is_file()

    sbom = json.loads((out_dir / "sbom.cdx.json").read_text(encoding="utf-8"))
    assert sbom["specVersion"] == "1.5"
    licenses = json.loads((out_dir / "licenses.json").read_text(encoding="utf-8"))
    assert licenses["packages"][0]["license"] == "Apache-2.0"

    checksums = (out_dir / "SHA256SUMS").read_text(encoding="ascii").splitlines()
    wheel_hash = hashlib.sha256(b"wheel-bytes").hexdigest()
    sdist_hash = hashlib.sha256(b"sdist-bytes").hexdigest()
    assert checksums == [
        f"{wheel_hash}  {wheel.name}",
        f"{sdist_hash}  {sdist.name}",
    ]

    provenance = json.loads((out_dir / "provenance.json").read_text(encoding="utf-8"))
    assert provenance["schema"] == "yantra-release-provenance-v1"
    assert provenance["signed"] is False
    assert provenance["network_used"] is False
    assert provenance["known_non_reproducible"]
    artifact_names = {artifact["name"] for artifact in provenance["artifacts"]}
    assert artifact_names == {wheel.name, sdist.name}
    input_paths = {item["path"] for item in provenance["build_inputs"]}
    assert {"pyproject.toml", "uv.lock", "src/yantra/_version.py"} <= input_paths
    assert provenance["commit"] == "unknown"
    assert provenance["dirty"] is True


def test_provenance_records_injected_git_and_tool_state(
    inventory_module: ModuleType, tmp_path: Path
) -> None:
    artifact = tmp_path / "yantra-0.2.0.tar.gz"
    artifact.write_bytes(b"artifact")
    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    provenance = inventory_module.collect_provenance(
        tmp_path,
        [artifact],
        commit="0123456789abcdef",
        dirty=True,
        python_version="3.12.7",
        uv_version="uv 0.13.0",
    )

    assert provenance["commit"] == "0123456789abcdef"
    assert provenance["commit_available"] is True
    assert provenance["dirty"] is True
    assert provenance["dirty_known"] is True
    assert provenance["python"] == "3.12.7"
    assert provenance["uv"] == "uv 0.13.0"
    assert provenance["artifacts"][0]["sha256"] == hashlib.sha256(b"artifact").hexdigest()
    assert provenance["signing"] == "not performed"


def test_inventory_main_rejects_missing_artifacts(
    inventory_module: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    lock_path = tmp_path / "uv.lock"
    _write_lock(lock_path)
    code = inventory_module.main(
        ["--dist", str(tmp_path / "missing"), "--lock", str(lock_path), "--out", str(tmp_path)]
    )
    assert code == 1
    assert "failed" in capsys.readouterr().err.lower()
