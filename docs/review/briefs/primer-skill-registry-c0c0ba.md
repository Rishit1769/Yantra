Approved §10 skill packages. Validate bounded JSON manifests, exact declared resource bytes, compatibility and canonical package digest. POSIX directory load requires pinned no-follow relative descriptors and bounded scans; unsupported hosts use immutable mapping seam. No approvals or grants inferred from declared capabilities. Test tests/unit/test_v1_skill_manifest.py. Version registry/review and dependency resolution pending.


Registry validates exact package identity and limits, quarantines imports, and resolves pinned exact dependency locks under current policy and available_tools. Install SkillReviewVerifier on host-owned SkillRegistry; per-call SkillReviewAuthority is metadata. Verifier keys on owner/tenant, action, reviewer, policy, skill version/digest, scopes and tools. Missing verifier refuses approval/revocation. Resolution never increases grants. Focused: tests/unit/test_v1_skill_registry.py. Discovery and runtime resource loading are separate.


SkillRegistry.discover exposes bounded read-only current principal metadata, filtered by ID substring, exact numeric version, tags and declared capabilities. Quarantined/revoked remain status only. Optional canonical tags enter digest only if nonempty; require_manifest_integrity validates tags independently even for constructed manifests with matching digest.


SkillBuilder validates immutable packages and runs bounded inert exact offline case sets. Generated approval through any registry path requires host-installed SkillCandidateEvaluator confirming the exact candidate before human review; SkillBuilder.confirm revalidates and executes current cases. Builder-only report is not review evidence. No eval gate on revoke or local/imported approval. Tests: tests/unit/test_v1_skill_builder.py.


1c30dc4 SkillSupplementAdapter is explicit host turn port, binds owner/tenant/instance and exact root and entire resolution digests. Re-resolve using live policy and intersection of host tools and turn authorization. Only selected bounded strict UTF-8 text as external untrusted data. No dispatch gate here. Tests: tests/unit/test_v1_skill_supplements.py.


cc547f3 PinnedSkillDispatchGuard re-resolves exact pinned graph under current host policy and narrows only explicitly contributed tools. Optional engine guard runs in existing authorization and final dispatch recheck even for unbound paths. Durable still-current path reused; no skill-originated grants. tests/unit/test_v1_skill_dispatch_revocation.py.


6274caf optional SkillPackageIndex holds bounded verified manifest/digests and opaque SkillPackageHolder, no bytes. Discover/review metadata do not load. SkillRegistry.load_selected_resources performs current graph/policy checks then exact selected bounded bytes/digests. Legacy resolve materializes after auth; selective engine integration pending. Deferred generated approval fails closed absent exact materialized evaluation.


Deferred runtime (3f519a1, §§10.2–10.4): Registry.resolve_metadata shares exact approval/policy/graph checks with legacy resolve without touching package bytes. SkillSupplementAdapter checks declared paths and text metadata before select-load, passes captured resolution digest to verify under the registry lock before any loader call, and rechecks returned pins. PinnedSkillDispatchGuard uses metadata only. Target test_v1_skill_{registry,supplements,dispatch_revocation}.py and test_v1_context_runtime_supplements.py.
