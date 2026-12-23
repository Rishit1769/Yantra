FORCE-Task: T-F14-relay-service
FORCE-Domain: remote-relay
FORCE-Lane-Slot: 2
FORCE-Parallel-Reason: Correction of the same relay-service files; disjoint from the remote host lane.

# Goal (correction)
In /Users/rishitsingh/Coding /Yantra, your uncommitted relay files fail `uv run pyright` in the DEFAULT environment (`uv sync --locked --all-groups`, no extras): 41 errors in src/yantra/remote/relay_app.py and 8 in src/yantra/remote/relay_discord.py (unknown types from fastapi/cryptography). relay_discord.py also imports cryptography at module top level (lines 19-20), which breaks importing it without the extra.

# Decisions
- Follow the pattern already used in src/yantra/remote/connection.py:92-110: import optional modules with `importlib.import_module(...)` inside functions, typed as `Any`, and keep module-level imports stdlib/pydantic/yantra only. Do the same for fastapi/starlette usage in relay_app.py (build the app inside `create_relay_app`, annotate request/response objects as `Any`, keep public signatures typed with yantra types).
- Behaviour must not change; all tests in tests/unit/test_v1_remote_relay.py must still pass with the extra and skip cleanly (importorskip) without it.
- Do not add `# pyright: ignore` blanket comments or change pyright config.

# Scope
Only src/yantra/remote/relay_app.py, relay_discord.py (and relay_core.py/relay_telegram.py only if needed for the same reason), tests/unit/test_v1_remote_relay.py if import style needs adjusting. Do not stage or commit.

# Checks (all must pass)
uv sync --locked --all-groups ; uv run pyright ; uv run ruff check . ; uv run ruff format --check . ; uv run pytest -q tests/unit/test_v1_remote_relay.py ; uv sync --locked --all-groups --extra relay ; uv run pyright ; uv run pytest -q tests/unit/test_v1_remote_relay.py ; uv sync --locked --all-groups

# Reply
Max 6 lines: pyright counts in both environments, test counts, then LANE NOTES:.
