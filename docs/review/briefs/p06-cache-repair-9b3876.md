FORCE-Task: T-F04-context-definition-cache
FORCE-Domain: context-compiler

# Goal
In /Users/rishitsingh/Coding /Yantra, check Git status and exact partials first. Approved dream_build.md 1711–1719. Preserve specification bytes and Status.

# Decisions already made
Existing cache draft exposes lookups and all keys by caller-supplied owner labels. Bind it to an authenticated host principal (or require exact separate trusted principal on every operation), prevent cross-scope lookup/insertion/enumeration, keep bytes and LRU bounded. Test foreign keys and existing eviction. No engine changes.

# Code map and scope
Only src/yantra/context/definitions.py, context exports, cache tests and context compiler docs. Other active work is disjoint. No staging or commits, pushes, deployment, external calls, or credential exposure.

# Checks
Focused pytest, Ruff lint and format, and Pyright. Report precise changes, evidence, limitations and LANE NOTES.
