# Distribution verification and release inventory

Status of this document: **implemented local tooling, not release authorization.**
Package version remains `0.2.0` in `src/yantra/_version.py`. Version `1.0.0`,
tagging, publishing, signing, and notarization require separate release
authorization and are **not performed**.

## Commands

Run from the repository root:

```bash
# Build wheel and source distribution with the locked environment
uv lock --check
uv build

# Verify archive contents, metadata, entry points, and write SHA256SUMS.txt
uv run python scripts/verify_release_artifacts.py --dist dist

# Clean-install verification in fresh temporary environments outside the checkout
uv run python scripts/verify_clean_install.py
# or against existing artifacts
uv run python scripts/verify_clean_install.py --dist dist

# Offline SBOM, license inventory, checksums, and build provenance
uv run python scripts/generate_release_inventory.py --dist dist --out build/release-inventory
```

`scripts/verify_clean_install.py` builds artifacts into a temporary directory
unless `--dist` is supplied, verifies them with
`yantra.devtools.artifacts.verify_artifacts`, then for both the wheel and the
sdist creates a fresh temporary virtual environment, installs the artifact with
`uv pip install --python <venv>`, and runs from a temporary working directory:

- `yantra --version` (matches the package version)
- `yantra doctor` (exit 0; output checked not to contain runtime credential values)
- `yantra quickstart` twice (exit 0, deterministic output, no network)

It removes its temporary directories and prints a JSON summary containing the
Python version, platform, uv version, artifact SHA-256 values, and per-command
checks. The installer tries `uv pip install --offline` first and only falls back
to normal resolution when the local uv cache cannot satisfy the build or
dependency metadata; the summary records which mode was used.

`scripts/generate_release_inventory.py` uses no network and performs no signing.
It writes:

- `sbom.cdx.json` — CycloneDX 1.5 JSON SBOM for dependencies pinned in `uv.lock`,
  with name, version, PyPI purl and SHA-256 hashes where the lockfile records them.
- `licenses.json` — license inventory from installed distribution metadata in the
  current environment; packages without usable license metadata are marked
  `"license": "UNKNOWN"` and `"known": false`.
- `SHA256SUMS` — checksums for the release artifacts.
- `provenance.json` — exact Git commit, dirty flag, Python/uv versions, hashed
  build inputs, artifact hashes, and a list of known non-reproducible elements.

## Sdist hygiene

`[tool.hatch.build.targets.sdist]` in `pyproject.toml` excludes `docs/review/**`,
`*.out`, `*.log`, `dist/**`, `.env*`, caches, and compiled Python files even when
they exist untracked in the working tree. The artifact verifier rejects archives
containing any of those paths, review-workspace files, generated/private paths,
or secret configuration files.

## Honest verification status

| Area | Status |
|---|---|
| Local artifact build and verifier | Implemented; see executed check results below |
| Clean install of wheel and sdist outside checkout | Implemented; verified locally on macOS, Python 3.12 environment class as reported by the JSON summary |
| Clean-install CLI checks (`--version`, `doctor`, `quickstart`) | Implemented and executed locally |
| Offline CycloneDX 1.5 SBOM / license inventory / checksums / provenance | Implemented; generated from `uv.lock` and artifacts |
| Ubuntu/Linux clean-install matrix (Python 3.12, 3.13, 3.14) | **Pending hosted CI evidence**; not executed here |
| Windows clean-install matrix (Python 3.12, 3.13, 3.14) | **Pending hosted CI evidence**; not executed here |
| macOS Python 3.12–3.14 full matrix | Only the local interpreter used for the run is evidenced by this task |
| Artifact signing and platform notarization | **Pending protected release keys and release authorization**; not performed |
| Version `1.0.0` release contract | **Pending release authorization**; package version stays `0.2.0` |

Local execution is not a substitute for hosted OS/Python matrix results. Do not
describe Linux, Windows, or the full 3.12–3.14 cross-platform matrix as verified
until the corresponding hosted jobs pass on the candidate commit. Signing,
notarization, vulnerability scanning against a live advisory feed, and publication
are out of scope for these offline scripts and remain release-authorized work.

## Known non-reproducible elements

Build provenance records these rather than claiming bit-for-bit reproducibility:

- archive timestamps and gzip header metadata unless the build honors `SOURCE_DATE_EPOCH`;
- zip/tar member ordering and compression output from the local backend/zlib;
- build backend, Hatchling, and Python patch versions in the build environment;
- installed dependency resolution if an installer ignores `uv.lock` pins.

`provenance.json` records `"signed": false`, `"signing": "not performed"`, and
`"network_used": false`. No signature or attestation is claimed.
