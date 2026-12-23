"""Write the metadata needed to reproduce a CI failure.

Only an explicit allowlist of environment variables is recorded, never the whole
environment, because the output is uploaded as a build artifact.
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import subprocess
import sys
from pathlib import Path

ENV_ALLOWLIST = (
    "GITHUB_SHA",
    "GITHUB_REF",
    "GITHUB_WORKFLOW",
    "GITHUB_JOB",
    "GITHUB_RUN_ID",
    "GITHUB_RUN_ATTEMPT",
    "RUNNER_OS",
    "RUNNER_ARCH",
    "ImageOS",
    "ImageVersion",
    "TZ",
)


def main() -> None:
    root = Path(__file__).resolve().parents[1]
    uv = subprocess.run(["uv", "--version"], capture_output=True, text=True, check=False)
    metadata = {
        "python": sys.version,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "uv": uv.stdout.strip(),
        "uv_lock_sha256": hashlib.sha256((root / "uv.lock").read_bytes()).hexdigest(),
        "env": {name: os.environ[name] for name in ENV_ALLOWLIST if name in os.environ},
    }
    out = root / "reports" / "repro.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
