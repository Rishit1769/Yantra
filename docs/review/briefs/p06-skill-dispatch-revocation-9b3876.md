FORCE-Task: T-F07-skill-dispatch-revocation
FORCE-Domain: skill-registry

# Goal
Ensure revoking an exact pinned skill prevents new dispatch under that skill's contribution in the normal local engine. Repository /Users/rishitsingh/Coding /Yantra. Check Git and relevant files first. Approved §§10.2–10.4.1, lines 2114–2147, plus 1690–1708 context trust.

# Decisions already made
1c30dc4 supplies fixed exact full-graph per-turn skill resource pin and lower-trust supplements. It cannot prevent a model response from using a now-revoked skill after the model call. Reuse live policy/registry checks at the engine's existing tool authorization points, including reauthorization after approval waits and before irreversible dispatch. An explicit host-bound skill contribution may only narrow access; preserve base run permissions outside that contribution, no grants from package text, and no default behavior change. Consider existing approved effect journal/playback boundaries, avoid expanding authority or unnecessary new interfaces.

# Code map
src/yantra/skills/supplements.py exact runtime graph, registry.resolve, src/yantra/runtime/engine.py existing authorization and durable reauthorization sites, tools policy and existing runtime tests.

# Scope
Minimal skill/runtime policy integration, focused tests and skill-engine doc. No storage, context definitions, tools unrelated to exact run checks, approved spec, credentials, staging, commits, pushes or deployment.

# Red first
Prove a skill is revoked during the model call or approval wait and no dependent handler runs. Test unchanged unrelated allowed tool path, pinned dependency revocation, missing/bad live host authority and no skill-originated escalation. Preserve journal behavior.

# Checks
Run focused skill, engine and durable dispatch tests, Ruff lint/format and Pyright. Report actual results.

# Parity
Explicit trusted host opt-in only. Preserve configured enforcement and existing authority intersection.

# Reply
Changed paths, exact checks and concise LANE NOTES. Do not stage.
