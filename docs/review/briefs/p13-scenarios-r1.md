FORCE-Task: T-R-SCENARIOS
FORCE-Domain: scenarios

# Goal
Repository: /Users/rishitsingh/Coding /Yantra (path has a space). Add offline, deterministic integration tests for the four approved scenarios in dream_build.md chapter 28 (lines 4582-4661); read them first. Put them in `tests/scenarios/`, one file per scenario. Compose real YANTRA modules, using mocks only for model providers (src/yantra/providers/mock.py), external HTTP (Gmail/Graph/calendar/relay platforms via httpx.MockTransport or the existing fakes in tests/unit), and the clock.
- A: Local coding and verification.
  - Granted workspace scope.
  - Root task proposes a DAG with read, implement and verify children (workflows + agents delegation).
  - Workspace tools produce a diff in a tmp repo.
  - An approved test command runs in the restricted worker.
  - The verifier uses the actual exit code. A failing test yields a partial status with evidence refs.
  - No PR without a configured GitHub tool and approval.
- B: Phone email and calendar assistant.
  - A remote Telegram/Discord request goes through ingress, then the host.
  - The calendar effect requires independent local approval, with a preview containing timezone, attendees and notifications.
  - It is journaled.
  - The reply draft is saved under its grant, and only a draft ref is returned.
  - No send is possible.
  - Host offline means the relay cannot settle.
- C: Scheduled workflow and recovery.
  - A pinned workflow and recurrence have an occurrence claimed once (SQLite schedule store).
  - A crash after notification acceptance gives outcome unknown, which is reconciled before repeat.
  - Disabling stops admissions.
  - Bounded catch-up.
- D: Evaluated strategy and skill reuse.
  - Offline evaluation compares baseline and candidate.
  - The adaptation candidate is reviewed and activated for new runs only.
  - A skill candidate is manifest-validated and quarantined pending review.
  - Revert to baseline leaves policy and pinned runs unchanged.

Add `docs/guides/v1-scenarios.md` describing what each test proves and what remains live-only (real accounts, real platforms).

# Rules
- Discover APIs from existing modules and tests/unit/test_v1_*.
- Do not modify src/ unless an integration gap is found. In that case, make a minimal fix and list it under SOURCE FIXES. If the gap is large, use xfail(strict=True) with a reason and report it.
- Do not touch tests/security (a parallel lane).

# Scope
tests/scenarios/**, docs/guides/v1-scenarios.md, plus minimal source fixes.

# Checks
uv run ruff check . && uv run ruff format --check . && uv run pyright && uv run pytest -q tests/scenarios && uv run pytest -q

# Reply
Files, test counts, SOURCE FIXES, xfails, LANE NOTES. Do not commit.
