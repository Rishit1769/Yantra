"""Full-screen Textual terminal UI for the Yantra coding-agent harness."""

from __future__ import annotations

from pathlib import Path
from uuid import UUID

from yantra.app.session import HarnessSession
from yantra.app.settings import Settings
from yantra.app.tui.app import SessionFactory, SessionLike, YantraApp


async def run_tui(
    settings: Settings,
    workspace: str | Path,
    *,
    resume: UUID | None = None,
    session_factory: SessionFactory = HarnessSession.open,
) -> int:
    """Run the full-screen TUI and always close the session on exit."""
    app = YantraApp(settings, workspace, resume=resume, session_factory=session_factory)
    try:
        result = await app.run_async()
    finally:
        await app.shutdown()
    return int(result or 0)


__all__ = ["SessionLike", "run_tui"]
