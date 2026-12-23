FORCE-Task: T-F15-desktop-client
FORCE-Domain: desktop

# Goal
Repository: /Users/rishitsingh/Coding /Yantra (path has a space). The approved spec leaves the desktop shell toolkit undecided until it is benchmarked. Tauri is only a candidate (dream_build.md lines 855-860, 3962-3972, 4046-4053, 5190-5218, 5249). Build only what is toolkit-neutral and verifiable now:
1. `src/yantra/desktop/` is a pure-Python, toolkit-neutral client core. It provides view models/controllers over RuntimeServiceClient (src/yantra/runtime/service/client.py) for: setup status (active model, account, session, host, storage mode), sessions list/create, agent task runs with status labels (queued, running, waiting approval, completed, partial, cancelled, outcome unknown), Connect and Remote pairing actions (reuse the client methods accounts_* / remote_* exactly as the CLI does in src/yantra/cli_runtime.py), an approval view (exact preview plus approve/deny with expected digest), and an event inspector that uses cursor reconnect and dedup and renders through yantra.cli_events redaction. Closing the desktop client detaches it and never stops the consented host service. It never starts a background service without explicit consent.
2. `scripts/desktop_toolkit_benchmark.py` is a reproducible harness that measures a candidate shell command: cold/warm startup to readiness, idle/active process-tree RSS over a window (default 5 minutes, configurable), and bundle size of a given path. It writes JSON. Use psutil only if it is already a dependency; otherwise use stdlib-only fallbacks per OS and mark any unavailable metric as null. It must not claim results. It does not run in the test suite except through a tiny self-test that uses a python subprocess as the "candidate".
3. Write docs/features/desktop.md and mark the status honestly. Client core: Implemented. Shell toolkit: Candidate, pending benchmark (no toolkit selected). Benchmark harness: Implemented, no results claimed.

# Constraints
- Core yantra must not import desktop modules, and desktop must not import any GUI toolkit. No new dependencies. Pyright strict must stay clean in the default env.
- Never render credentials or unrestricted raw payloads.

# Scope
src/yantra/desktop/**, scripts/desktop_toolkit_benchmark.py, tests/unit/test_v1_desktop*.py, docs/features/desktop.md. Nothing else (in particular, do not touch src/yantra/inspector, which a parallel lane owns).

# Red first
Use a fake client: status labels map correctly; approval requires a digest and defaults to deny on ambiguity; event reconnect dedups by sequence and preserves outcome unknown; detach does not call any shutdown method; redaction strips seeded secret values; benchmark self-test produces JSON with the expected keys.

# Checks
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q tests/unit -k desktop && uv run pytest -q

# Reply
Files, test counts, deviations, LANE NOTES. Do not commit.
