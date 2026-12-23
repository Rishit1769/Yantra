FORCE-Task: T-F09-effect-authority-provisioning
FORCE-Domain: effect-recovery

# Goal
Implement trusted SQLite journal writes for exact effect approval and lease authority consumed by transaction A. Repository: /Users/rishitsingh/Coding /Yantra. Inspect current Git and relevant files. Do not commit, push or deploy.

## Decisions already made
8d626aa includes A/B/C and pre-dispatch proof. Approved dream_build.md lines 1199–1210, 2490–2509 and 2710–2737 require exact approval, live fence, expiry and no approval replay. Use existing ApprovalRequest/ApprovalDecision and EffectBinding/LeaseFence shapes. Add a narrow internal writer function for persisting a granted trusted decision, requiring authenticated owner/tenant and exact invocation/proposal digest/policy/epoch, decision verifying the bound approval preview, live deadline and immutable single-use ID. A transport or model must not mint approval; require complete trusted human/boundary context and never persist raw preview/body. Add a bounded monotone lease-fence provisioning or rotation function with host identity, scoped token/version CAS and expiry, and no stale reactivation. If current schema cannot represent workflow approval execution binding cleanly, add an additive field/table and update fixtures conservatively. Keep retries denied without originally persisted authority. Original grant/retry-authority provisioning beyond the single approval and full runtime writer integration follow separately.

## Scope and checks
Only effect_sql.py, existing focused effect tests if needed, new tests/unit/test_v1_effect_authority_provisioning.py and docs/architecture/sqlite-effect-authority.md. No edits to sqlite.py, engine.py, ApprovalStore or other lane files. Test one genuine trusted-grant fixture flows through A without raw SQL seeding for approval/lease, tampered/expired/foreign decision denial, stale fence and replacement/reuse races, no resetting consumed grant, and no persisted preview/credentials. Run focused effect suites, Ruff and strict Pyright. Report exact commands, assumptions and LANE NOTES.
