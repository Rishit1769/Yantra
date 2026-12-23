FORCE-Task: T-F07-skill-deferred-runtime
FORCE-Domain: skill-registry

# Goal
Correct the reviewed deferred runtime draft in /Users/rishitsingh/Coding /Yantra. Check Git and task paths before editing. Approved 2114–2147. Preserve the current partial implementation.

# Delta
The supplement checks the captured digest in resolve_metadata and rechecks the result after load_selected_resources, but the latter computes the live graph under a separate lock and calls _load_selected before comparing the captured graph. Pass the expected resolution digest into load_selected_resources as an optional compatible argument and compare inside the registry lock immediately before any loader call, because the digest binds root, manifest, dependencies and capability set. Preserve typed supplement pin mismatch semantics. Existing unaffiliated callers must keep their behavior. Use a focused test which makes the first metadata pass appear current but supplies a stale pin at the actual load boundary; assert zero loader calls and pin denial. Keep the existing zero-read dispatch tests.

# Scope and checks
Only existing changed skill registry/supplements files, skill tests, and skill-engine docs. No staging or commit. Run focused tests, Ruff lint and format, and Pyright. Give LANE NOTES.
