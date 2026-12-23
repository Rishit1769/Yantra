## Goal
Correct inherited lineage contract issues in approved dream_build.md §3.1 and §3.4 (lines 955–960 and 1079–1103), with credential handling per §27.3.
## Decisions already made
Use UUID for owner_id in Lineage, DerivedLineage and aggregate internals, matching Principal.owner_id. Require keyword-only trusted owner_id: UUID and current_provider_policy_version: int inputs to authorize_lineage_access. Compare lineage ownership against that owner and deny on mismatch. Compare lineage provider policy version with the explicit current provider policy version, independent of the live runtime ConfigEpoch.policy_version; preserve runtime epoch rollback and stale grant/ceiling checks. The caller resolves current source/account policy and authenticated owner, and must deny before calling if it cannot resolve them. Keep conservative existing derivation and no I/O. For datetime awareness check both tzinfo and utcoffset. Use bounded payload-free validator messages and fullmatch for scope terms/dependencies.
## Code map
Repository /Users/rishitsingh/Coding /Yantra. See src/yantra/core/identity.py, src/yantra/core/lineage.py, tests/unit/test_v1_lineage.py and docs/specifications/lineage-contract.md.
## Scope
Edit only lineage.py, test_v1_lineage.py and lineage-contract.md. Do not modify the approved spec or other dirty changes. Do not commit, push, deploy, expose credentials or modify other repositories. Host execution, no isolation claims.
## Red first
Test a UUID owner beginning with a digit, different authenticated owner denial, eligible provider policy version numerically different from runtime epoch, and provider policy version mismatch despite matching epoch.
## Checks
Run uv run pytest tests/unit/test_v1_lineage.py, and Ruff lint/format on the two Python files.
## Parity
Pure Python offline. Keep trusted caller inputs explicit for the later runtime integrations.
## Reply
At most eight lines with files, behavior, red/green results and remaining issues.
