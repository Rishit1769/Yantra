FORCE-Task: T-F04-definition-route-binding
FORCE-Domain: context-compiler
FORCE-Lane-Slot: 2
FORCE-Parallel-Reason: Definition cache binding does not edit the context assembly or compiler files used by the schema dependency lane.

# Goal
In /Users/rishitsingh/Coding /Yantra extend the existing scoped definition cache binding for exact purpose/destination, owner/account, source revision, grant, provider-policy revision, skill digest and model/tokenizer revision. Check Git and scoped files first. Approved §§7.3 and 7.5 (1713–1753). 540f16f verifies post-authority entry/expiry checks.

# Decisions
Use additive typed, immutable, bounded host binding metadata linked to existing DefinitionAdmission, DefinitionKey and exact equality checks. Preserve older in-process callers and keep the plain internal cache usable. A legacy admission may not satisfy a fully bound provider-context fetch. Provide an opt-in exact-route entry point or equivalent checked path using the same stored object, LRU and cached evidence reauthorization, never a duplicate cache. A skill digest must be exact and required for a skill when using the route-bound path; no new authority or credentials. Support exact invalidation for changed route dimensions where existing APIs accept matching selectors. Runtime integration remains separate and is not part of this task.

# Scope and checks
Only src/yantra/context/definitions.py and package exports if needed, existing scoped definition tests and docs/architecture/context-engine.md. Do not touch concurrent assembly/compiler work or context-compiler.md. Prove independently changed dimensions and legacy evidence cannot satisfy a bound fetch, live denial still wins, invalidation isolates unrelated entries, and old callers retain bounded behavior. Run focused pytest, Ruff and Pyright. Do not stage, commit, or edit approved spec. Include LANE NOTES.
