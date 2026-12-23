FORCE-Task: T-F04-authorized-schema-ranking
FORCE-Domain: context-compiler

# Goal
In /Users/rishitsingh/Coding /Yantra preserve dependencies of a disclosed authorized tool schema under bounded context selection. Check Git and files. Approved §§7.3 and 7.5, 1713–1726 and 1741–1753. 017903c adds authorized host capability tags; reuse prior rank, costs and compiled segment policy.

# Design
Add bounded optional trusted tool-dependency metadata to existing runtime context settings, validated at assembly. Rank only authorized optional schemas using existing task/cost order. Admit an optional tool only when all transitive required schemas are authorized and the complete incremental closure fits the same context budget. Shared dependencies cost once; dependency tools already authorized may remain independently eligible. A missing/forbidden dependency for a mandatory schema refuses generically before provider dispatch without naming the forbidden tool. Expand mandatory closure before budget check; never promote a disallowed tool. Reject malformed cycles and bounded-graph violations for relevant tools. Leave no-dependency ordering, hash, obligations and provider schemas compatible. Use the existing compiler's single bounded token estimation and admission path, avoiding repeated compilation or duplicating estimators.

# Scope
src/yantra/context/{assembly,compiler}.py, private context dependency helper if needed, focused context tests, docs/architecture/context-compiler.md. No model gateway, runtime policy, definition cache, approved spec, staging or commit. Test budget atomicity, transitive and shared closure, absence/denial/cycles, mandatory expansion, deterministic use, and no-dependency parity. Run targeted pytest, Ruff and Pyright. Report LANE NOTES.
