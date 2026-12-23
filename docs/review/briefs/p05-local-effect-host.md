FORCE-Task: T-F09-local-effect-host
FORCE-Domain: runtime-host

# Goal
Configure the reviewed durable SQLite effect journal through the explicit LocalHost trust boundary. Repository: /Users/rishitsingh/Coding /Yantra. Check Git and related files first. Do not commit, push or deploy.

## Decisions already made
e3641fe integrates actual main migration, SQLiteEffectJournal, EffectAuthoritySource and SQLiteReserveConfig. 193db64 persists host run transitions. Approved dream_build.md lines 859–872, 2288–2327, 2490–2509. Add an explicit host-owned configuration option for selected durable effect support using paired authority and reserve; keep no-reserve local read-only behavior and explicit ephemeral memory. Only successful SQLite selection with verified reserve and authority can expose guarded effect capability. Provide a trusted host access seam for journal settlement even after pressure causes capability for new work to become false. Keep model/transport parameters unable to construct this config, and never start external dispatch in this unit. Preserve known close/cancellation behavior and resource cleanup.

## Scope and checks
Only src/yantra/runtime/host.py, tests/unit/test_v1_local_effect_host.py, docs/architecture/local-host-persistence.md. Avoid engine.py and all storage edits. Test default/off behavior, memory rejects effect config, unsupported reserve/config fail closed, actual SQLite opens under fixture trusted authority and exposes owner-bound journal after validated capability, and cancellation/close behavior. Run related host/writer tests, Ruff and strict Pyright. Report exact checks and concise LANE NOTES.
