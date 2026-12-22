"""Optional, explicitly opened run inspector over authenticated service reads.

The core runtime never imports presentation dependencies. This package is a
dependency-free stdlib backend that projects redacted service event pages into
a timeline, task DAG, tool outcomes, cost estimate and failure details, with
filtered JSON export and a minimal server-rendered HTML view.
"""

from __future__ import annotations

from yantra.inspector.export import export_events, export_json
from yantra.inspector.projection import (
    fetch_run_events,
    project_cost,
    project_dag,
    project_failures,
    project_run,
    project_timeline,
    project_tools,
)
from yantra.inspector.server import (
    InspectorConfigurationError,
    InspectorServer,
    run_inspect_command,
)

__all__ = [
    "InspectorConfigurationError",
    "InspectorServer",
    "export_events",
    "export_json",
    "fetch_run_events",
    "project_cost",
    "project_dag",
    "project_failures",
    "project_run",
    "project_timeline",
    "project_tools",
    "run_inspect_command",
]
