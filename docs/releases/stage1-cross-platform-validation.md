# v1.0.0 release readiness, Stage 1: cross-platform validation and CI

Date: 2026-12-23. Hosted evidence: [CI run 51265911210][run] on commit `e6f4675`.

**Verdict: Stage 1 is not passed.** Linux x86_64 and ARM64 are fully green. macOS
ARM64 has one failing timing assertion. Windows x86_64 fails tests and type
checking because durable storage does not work there.

[run]: https://github.com/Rishit1769/Yantra/actions/runs/51265911210

## 1. Audit of `1c794c4`

The commit replaced a fixed approval "now" (2026-12-22) in two tests with the real
clock, and added `/proc` memory sampling to the desktop benchmark. Both are sound.
Its container runs left one Python 3.13 failure unidentified (section 5).

## 2. Hosted results

| Platform | Runner | Python 3.12 / 3.13 / 3.14 tests | Lint, format, types | Wheel and sdist install |
|---|---|---|---|---|
| Linux x86_64 | `ubuntu-24.04` | pass / pass / pass (3727 passed, 12 skipped) | pass | pass |
| Linux ARM64 | `ubuntu-24.04-arm` | pass / pass / pass (3727 passed, 12 skipped) | pass | pass |
| macOS ARM64 | `macos-26` | 1 failed, 3727 passed, 11 skipped on each | pass | pass |
| Windows x86_64 | `windows-2025` | 321–322 failed, 66 errors, 3268–3269 passed, 83 skipped | lint and format pass; types fail (145 errors) | pass |

`uv audit --locked` passed (`ubuntu-24.04` static job). Intel macOS and Windows
ARM64 are outside the requested matrix and are untested.

### macOS failure

`test_quick_profile_cli_tiny_run_under_five_seconds` took 5.1–6.0 s. It takes
3.1–3.7 s on hosted Linux and passed locally. It had never run on hosted hardware:
the benchmark harness is newer than the previous hosted commit. Two Windows cells
fail it too. The threshold was not changed (owner decision D2).

### Windows failures

| Root cause | Approximate share |
|---|---|
| `ArtifactByteUnsupportedError`: needs directory-relative, no-follow file operations | 183 |
| SQLite refuses to open with effects: emergency disk reserve cannot be verified | 102 |
| `OSError: Bad file descriptor`: `sqlite_backup._fsync_file` calls `fsync` on a read-only handle | 32 |
| Workspace tools, disk reserve and skill packages need the same POSIX operations | 54 |
| SQLite pre-migration backup cannot be written | 11 |
| Unix-socket runtime service tests, desktop benchmark memory sampling, capability probe, benchmark timing and others | under 10 |

Counts are by error message for Python 3.12 and overlap between failures and
errors. These are mainly product portability gaps, not test noise. Nothing was
skipped or marked expected-to-fail to hide them. The `uv build`, clean install and
smoke CLI steps pass on Windows, which does not show that durable storage works.

## 3. CI configuration

`.github/workflows/ci.yml`:

- Pinned labels for Linux x86_64, Linux ARM64, macOS ARM64 and Windows x86_64,
  each with Python 3.12, 3.13 and 3.14. All are standard hosted runners, free for
  public repositories.
- Static checks run as separate jobs on every OS, so they no longer mask tests.
- All optional extras are installed. Before this, the tests needing
  `cryptography` or `fastapi` were skipped in CI.
- Wheel and sdist are installed outside the checkout on every cell, and run even
  when tests fail.
- On failure, `pytest.log` (verbose test IDs, long tracebacks), `junit.xml` and
  `repro.json` (commit, runner image, Python, uv, lockfile hash; allowlisted
  variables only) are kept for 14 days. The repository is public, so treat these
  as public.

`release-candidate.yml` uses the same labels and extras. It runs on pull requests
and manual dispatch and was **not** run in this stage.

## 4. Fixes made

| Commit | Change |
|---|---|
| `4e2dfca` | Removed a 1-in-16 false failure and two coarse-clock assertions |
| `e69ebd8` | `parse_vm_stat` returns `None` instead of raising on Windows |
| `b970c7a` | `cryptography` 51.0.1, `certifi` 2026.11.20; audit went from 15 findings to 0 |
| `991460f` | CI matrix and failure evidence |

## 5. Test reliability audit

### Python 3.13 intermittent failure

- Original: one unnamed failure in a Linux container (`1 failed, 3695 passed`).
  The command kept only the summary line, so its identity **cannot be proven**.
- Reproduction: eight full runs on Linux 3.13 of the unfixed code gave one failure,
  `test_state_forgery_expiry_reuse_wrong_provider_and_redirect_rejected`. It also
  failed on hosted macOS 3.13 (run 51026398549).
- Mechanism: the test forged a signature by replacing its last character with `A`,
  which it already was 1 time in 16 (measured 244 of 4,000). Not Python-specific.
- Status: that test is fixed (3,000 consecutive passes). It is the **probable**
  cause of the original failure. Reopen if any unexplained 3.13 failure recurs.

### Time and clock dependencies

- Full Linux suite with the wall clock moved +400 days and +3650 days: no
  date-related failures. Three process-sampling tests fail under `libfaketime`
  even at zero offset, so they are tool artifacts and were not clock-checked.
- Not covered: clocks set backwards, time zones, DST transitions.
- Still load-sensitive: eight `elapsed <` wall-clock bounds in tests. One of them
  is the macOS failure above.

## 6. Local validation

| Environment | Result |
|---|---|
| macOS ARM64, Python 3.12.15 / 3.13.15 / 3.14.9, all extras | 3728 passed, 11 skipped on each |
| macOS ARM64 | ruff, format, pyright, lock check, audit, wheel and sdist install, smoke CLI: pass |
| Linux ARM64 container, Python 3.13 | 7 of 8 runs passed (the failure is described above) |
| Workflows | `actionlint` clean |

PostgreSQL live-parity tests are skipped without a disposable database and were
not run in this stage.

## 7. Release-blocker inventory

| Blocker | Class |
|---|---|
| Windows durable storage, workspace tools, skills, runtime service, type errors | Independently executable engineering, but needs owner scope approval (D1) |
| Benchmark timing bound on macOS and Windows | Requires owner approval (D2) |
| Hosted PostgreSQL live parity | Existing infrastructure (`scripts/verify-postgres-fixture.sh`, Docker on hosted Linux) |
| Version bump, tag, publication (§29.8, AGENTS.md §13) | Owner approval |
| `uv audit` as the vulnerability scanner of record (it is experimental in uv) | Owner approval |
| Desktop toolkit choice (A.4, §23.2) | Owner approval, after benchmarks on a host with a Rust toolchain |
| Google Workspace and Microsoft Graph live tests | External credentials |
| Telegram/Discord bots and provider APIs | External credentials |
| Signing and notarization (§29.8) | External credentials and expenditure |
| Bot relay hosting | Additional infrastructure or expenditure |
| Platform isolation backends (AC-F06, §9.2) | Additional infrastructure |
| Performance fleet and 24 h soak (§29.7) | Additional infrastructure or expenditure |

## 8. Infrastructure reuse

| Existing asset | Use |
|---|---|
| Public-repository hosted runners | Whole Stage 1 matrix at no cost, including the Windows host that was previously missing |
| `ci.yml`, `release-candidate.yml` | Extended rather than replaced |
| `verify_clean_install.py`, `verify_release_artifacts.py` | Cross-platform package checks |
| `uv audit` step already in CI | Vulnerability scanning |
| Local Docker | Linux ARM64 reproduction |
| Self-hosted runners | None registered |

Hosted runners do not supply the isolation, desktop or performance hosts.

## 9. Owner actions

**D1. Windows scope.** Choose one:

- (a) Recommended: authorize a Windows portability milestone that implements the
  missing handle-relative, no-follow and durable-flush operations. macOS and
  Windows are the stated initial priorities.
- (b) Ship v1.0.0 with durable storage declared unsupported on Windows. This
  changes the specification's platform commitment.

**D2. Five-second benchmark bound.** Choose one: keep it and make the harness
faster, or raise it for hosted runners (10 s would clear the observed 6.1 s).

Commands:

```bash
# Read the hosted results and download failure evidence
gh run view 51265911210 -R Rishit1769/Yantra
gh run download 51265911210 -R Rishit1769/Yantra -D ./ci-evidence

# Re-run only the failed jobs
gh run rerun 51265911210 -R Rishit1769/Yantra --failed

# Run the release-candidate workflow on main
gh workflow run release-candidate.yml -R Rishit1769/Yantra --ref main

# Reproduce on any host, including Windows (Git Bash or PowerShell)
uv sync --locked --all-groups --all-extras
uv run pytest -ra
```

Credentials, registrations, signing keys and hosts in section 7 belong to later
stages and were not started.

## 10. Stage 1 acceptance criteria

| Criterion | Status |
|---|---|
| Release blockers inventoried and classified | Met |
| Existing workflows audited before change | Met |
| Matrix covers four platforms and Python 3.12–3.14 | Met |
| Regression, lint, format, types, build, isolated installs configured and executed | Met |
| Runner availability verified | Met |
| Python 3.13 intermittent failure investigated | Met; probable cause, original identity unprovable |
| Time-dependence audit | Met, with the gaps listed in section 5 |
| Failure artifacts configured | Met; upload confirmed on six failing jobs |
| All cells green | **Not met**: macOS (3 test cells), Windows (3 test cells and static) |

Closure requires D1 and D2, then a green run on the resulting commit.
