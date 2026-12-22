#!/usr/bin/env python3
"""Build, verify and install YANTRA in fresh isolated environments.

The script intentionally uses only the standard library plus YANTRA's own
release artifact verifier. It builds the wheel and source distribution (unless
``--dist`` points at pre-built artifacts), verifies them, then installs each
archive into a separate temporary virtual environment outside the checkout and
runs the offline public CLI commands from a temporary working directory.

Temporary build, virtual environment and working directories are removed on
exit. A JSON summary is printed to standard output.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import venv
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_NAME = "yantra"
_SECRET_SUFFIXES = ("_KEY", "_TOKEN", "_SECRET", "_PASSWORD")


class CleanInstallError(Exception):
    """Clean install verification could not complete."""


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--dist",
        type=Path,
        default=None,
        help="use existing verified artifacts in this directory instead of building",
    )
    return parser.parse_args(argv)


def venv_python_path(venv_dir: Path, *, platform_name: str | None = None) -> Path:
    """Return the interpreter path inside ``venv_dir`` for the given platform."""
    name = platform_name if platform_name is not None else sys.platform
    if name == "win32":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def console_script_path(
    venv_dir: Path, script_name: str = SCRIPT_NAME, *, platform_name: str | None = None
) -> Path:
    """Return the installed console-script path for the given platform."""
    name = platform_name if platform_name is not None else sys.platform
    if name == "win32":
        return venv_dir / "Scripts" / f"{script_name}.exe"
    return venv_dir / "bin" / script_name


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _run(
    command: list[str],
    *,
    cwd: Path,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        command,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def _clean_environment() -> dict[str, str]:
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.pop("PYTHONHOME", None)
    env.pop("VIRTUAL_ENV", None)
    env["PYTHONNOUSERSITE"] = "1"
    return env


def _contains_secret(text: str, env: dict[str, str]) -> bool:
    for key, value in env.items():
        if key.endswith(_SECRET_SUFFIXES) and len(value) >= 8 and value in text:
            return True
    return False


def _import_yantra_distribution(dist_dir: Path, version: str) -> tuple[Path, Path]:
    src_dir = str(REPO_ROOT / "src")
    if src_dir not in sys.path:
        sys.path.insert(0, src_dir)
    from yantra.devtools.artifacts import ArtifactVerificationError, verify_artifacts

    try:
        wheel, sdist, _ = verify_artifacts(dist_dir, version=version)
    except ArtifactVerificationError as exc:
        raise CleanInstallError(f"artifact verification failed: {exc}") from exc
    return wheel, sdist


def _read_version() -> str:
    namespace: dict[str, object] = {}
    version_path = REPO_ROOT / "src" / "yantra" / "_version.py"
    exec(version_path.read_text(encoding="utf-8"), namespace)
    value = namespace.get("__version__")
    if not isinstance(value, str) or not value:
        raise CleanInstallError("could not read package version")
    return value


def _install_artifact(
    python_exe: Path, artifact: Path, *, cwd: Path, env: dict[str, str]
) -> dict[str, object]:
    uv = shutil.which("uv")
    if uv is None:
        raise CleanInstallError("uv executable was not found on PATH")
    base = [uv, "pip", "install", "--python", str(python_exe)]
    offline = _run([*base, "--offline", str(artifact)], cwd=cwd, env=env)
    if offline.returncode == 0:
        return {"offline": True, "command": "uv pip install --offline"}
    online = _run([*base, str(artifact)], cwd=cwd, env=env)
    if online.returncode != 0:
        detail = (online.stderr or online.stdout).strip().splitlines()
        tail = detail[-1] if detail else "unknown error"
        raise CleanInstallError(f"installation failed: {tail}")
    return {"offline": False, "command": "uv pip install"}


def _verify_cli(
    *,
    venv_dir: Path,
    version: str,
    work_dir: Path,
    env: dict[str, str],
) -> dict[str, object]:
    python_exe = venv_python_path(venv_dir)
    script = console_script_path(venv_dir)
    checks: dict[str, object] = {}

    import_result = _run(
        [str(python_exe), "-c", "import yantra; print(yantra.__file__)"],
        cwd=work_dir,
        env=env,
    )
    import_location = import_result.stdout.strip()
    resolved_import = Path(import_location).resolve() if import_location else None
    installed_inside = (
        import_result.returncode == 0
        and resolved_import is not None
        and venv_dir.resolve() in resolved_import.parents
    )
    checks["import_inside_venv"] = installed_inside
    if not installed_inside:
        raise CleanInstallError("installed package did not import from the temporary environment")

    version_result = _run([str(script), "--version"], cwd=work_dir, env=env)
    version_output = version_result.stdout.strip()
    expected_version = f"yantra {version}"
    checks["version"] = {
        "exit_code": version_result.returncode,
        "matches": version_result.returncode == 0 and version_output == expected_version,
    }
    if not checks["version"]["matches"]:  # type: ignore[index]
        raise CleanInstallError(f"unexpected --version output: {version_output!r}")

    doctor_result = _run([str(script), "doctor"], cwd=work_dir, env=env)
    doctor_output = doctor_result.stdout + doctor_result.stderr
    doctor_leaked = _contains_secret(doctor_output, env)
    checks["doctor"] = {
        "exit_code": doctor_result.returncode,
        "no_secret_values": not doctor_leaked,
    }
    if doctor_result.returncode != 0 or doctor_leaked:
        raise CleanInstallError("yantra doctor failed or disclosed credential values")

    first = _run([str(script), "quickstart"], cwd=work_dir, env=env)
    second = _run([str(script), "quickstart"], cwd=work_dir, env=env)
    deterministic = first.stdout == second.stdout and first.stderr == second.stderr
    checks["quickstart"] = {
        "exit_code": first.returncode,
        "second_exit_code": second.returncode,
        "deterministic": deterministic,
    }
    if first.returncode != 0 or second.returncode != 0 or not deterministic:
        raise CleanInstallError("yantra quickstart failed or was not deterministic")
    return checks


def _verify_one(
    *,
    kind: str,
    artifact: Path,
    version: str,
    temp_root: Path,
) -> dict[str, object]:
    venv_dir = temp_root / f"venv-{kind}"
    work_dir = temp_root / f"work-{kind}"
    work_dir.mkdir(parents=True, exist_ok=True)
    venv.create(venv_dir, with_pip=False, clear=True)
    env = _clean_environment()
    install = _install_artifact(venv_python_path(venv_dir), artifact, cwd=work_dir, env=env)
    checks = _verify_cli(venv_dir=venv_dir, version=version, work_dir=work_dir, env=env)
    return {
        "kind": kind,
        "install": install,
        "checks": checks,
        "ok": True,
    }


def verify_clean_install(dist_dir: Path | None = None) -> dict[str, Any]:
    version = _read_version()
    uv = shutil.which("uv")
    if uv is None:
        raise CleanInstallError("uv executable was not found on PATH")
    uv_version_result = _run([uv, "--version"], cwd=REPO_ROOT)
    uv_version = uv_version_result.stdout.strip() or "unknown"

    with tempfile.TemporaryDirectory(prefix="yantra-clean-install-") as raw_temp:
        temp_root = Path(raw_temp).resolve()
        if REPO_ROOT.resolve() in temp_root.parents:
            raise CleanInstallError("temporary directory must be outside the repository")
        if dist_dir is None:
            build_dir = temp_root / "dist"
            build = _run(
                [uv, "build", "--out-dir", str(build_dir)],
                cwd=REPO_ROOT,
            )
            if build.returncode != 0:
                detail = (build.stderr or build.stdout).strip().splitlines()
                tail = detail[-1] if detail else "unknown error"
                raise CleanInstallError(f"uv build failed: {tail}")
            artifacts_dir = build_dir
        else:
            artifacts_dir = dist_dir.resolve()

        wheel, sdist = _import_yantra_distribution(artifacts_dir, version)
        summaries: list[dict[str, object]] = []
        installations: list[dict[str, object]] = []
        for kind, artifact in (("wheel", wheel), ("sdist", sdist)):
            summaries.append(
                {
                    "kind": kind,
                    "name": artifact.name,
                    "sha256": sha256_file(artifact),
                }
            )
            installations.append(
                _verify_one(kind=kind, artifact=artifact, version=version, temp_root=temp_root)
            )

    return {
        "ok": True,
        "yantra_version": version,
        "python": platform.python_version(),
        "platform": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
        },
        "uv": uv_version,
        "artifacts": summaries,
        "installations": installations,
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        summary = verify_clean_install(args.dist)
    except (CleanInstallError, OSError, subprocess.SubprocessError) as exc:
        print(f"Clean install verification failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(summary, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
