FORCE-Task: T-F07-skill-manifest-validation
FORCE-Domain: skill-registry

# Goal
In /Users/rishitsingh/Coding /Yantra, check current Git and existing immutable manifest and local path contracts first. Implement validated bounded immutable skill package input, dream_build.md 2077–2135.

# Decisions already made
Parse versioned typed manifest, check runtime compatibility and exact package digest. Accept only bounded declared read-only resources, reject absolute/traversal links, unsafe paths, duplicates, undeclared executable code or unsupported schema. Treat instructions/resources as lower trust and declarations as requirements only. No execution or permission grants. Keep loader local, scope narrow and Windows/macOS path parity in mind. Registry approval/resolution and integration follow.

# Scope
Only new src/yantra/skills/ files, tests/unit/test_v1_skill_manifest.py, matching architecture doc. No runtime/gateway/artifact or global files. No staging, commit, push, deploy, or credentials. Preserve approved spec.

# Red first
Reject malformed/separator/device/link and size escape cases and demonstrate stable immutable digest across identical input bytes with exact resources.

# Checks
Focused tests, Ruff and Pyright. Repository locks matter, no unrelated dependency additions.

# Parity
No executable payloads or archive extraction in this seam unless existing safe bounded primitives apply.

# Reply
Exact changes, checks, remaining gaps and LANE NOTES.
