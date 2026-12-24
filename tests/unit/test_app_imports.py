"""Every package must load on its own, whatever a caller imports first."""

from __future__ import annotations

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import yantra
import yantra.providers
import yantra.runtime

_ROOT = Path(yantra.__file__).parent


def _import_alone(module: str) -> tuple[str, str]:
    completed = subprocess.run(
        [sys.executable, "-c", f"import {module}"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    return module, completed.stderr.strip()[-300:] if completed.returncode else ""


def test_every_package_imports_in_a_fresh_process() -> None:
    packages = sorted(
        ".".join(("yantra", *path.parent.relative_to(_ROOT).parts))
        for path in _ROOT.rglob("__init__.py")
    )
    assert len(packages) > 20
    with ThreadPoolExecutor(max_workers=4) as pool:
        failures = {name: error for name, error in pool.map(_import_alone, packages) if error}
    assert failures == {}


def test_lazy_exports_resolve_and_unknown_names_fail() -> None:
    for package in (yantra, yantra.providers, yantra.runtime):
        for name in package.__all__:
            assert getattr(package, name) is not None
        assert not hasattr(package, "does_not_exist")
