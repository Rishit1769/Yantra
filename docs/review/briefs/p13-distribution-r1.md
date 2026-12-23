FORCE-Task: T-F19
FORCE-Domain: distribution

# Goal
Repository: /Users/rishitsingh/Coding /Yantra (path has a space). Implement the locally verifiable parts of dream_build.md §29.1 (lines 4662-4679) and §29.8 (lines 5024-5043). Do not edit dream_build.md. Do not change the package version (src/yantra/_version.py stays 0.2.0). Do not tag, publish, push or sign; those require release authorization.

# Decisions
1. sdist hygiene: change [tool.hatch.build.targets.sdist] in pyproject.toml so that docs/review/**, *.out, run logs, .env*, dist/ and caches are excluded, even when present untracked in the working tree. Extend src/yantra/devtools/artifacts.py verify_artifacts to fail if any such path appears in an archive. Extend tests/unit/test_release_artifacts.py.
2. Clean install verification: add scripts/verify_clean_install.py (stdlib only). It:
   - builds via `uv build` into a temporary out-dir, unless --dist is given;
   - verifies the artifacts with the existing verifier;
   - creates a fresh venv in a temporary directory outside the checkout and installs the wheel with no index access beyond what is needed (use `uv pip install --python <venv>`, with locked deps resolved from the wheel's metadata);
   - runs from a temporary cwd: `yantra --version` (expect the version), `yantra doctor` (exit 0, no secrets) and `yantra quickstart` (offline, deterministic, exit 0);
   - does the same for the sdist;
   - removes the temporary directories.
   It is cross-platform (Windows venv Scripts/ paths). It prints a JSON summary including python version, platform and sha256 of the artifacts.
3. Supply chain: add scripts/generate_release_inventory.py (stdlib only). From uv.lock and built artifacts it produces:
   - a CycloneDX 1.5 JSON SBOM (components with name, version, purl and hashes from uv.lock);
   - a license inventory (from installed distribution metadata in the current env, marking unknowns explicitly);
   - SHA256SUMS for the artifacts;
   - build provenance JSON (exact git commit, dirty flag, python/uv versions, build inputs, and a list of known non-reproducible elements).
   Write all of it to an output dir. Use no network and claim no signing.
4. Add tests in tests/unit/test_v1_release_inventory.py. They use a tiny fixture uv.lock and fake artifacts; the clean-install script is tested at the unit level for argument parsing/path logic only (no build in unit tests).
5. Docs: docs/releases/distribution-verification.md documents the commands and the honest status: Linux/Windows matrix and signing/notarization are pending hosted CI/release keys; version 1.0.0 needs release authorization.

# Scope
pyproject.toml (sdist section only), src/yantra/devtools/artifacts.py, scripts/verify_clean_install.py, scripts/generate_release_inventory.py, tests/unit/test_release_artifacts.py, tests/unit/test_v1_release_inventory.py, docs/releases/distribution-verification.md. Do not touch src/yantra/tools (parallel lane).

# Checks
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q tests/unit -k "release" && uv run python scripts/verify_clean_install.py && uv run pytest -q

# Reply
Files, test counts, clean-install JSON summary, deviations, LANE NOTES. Do not commit.
