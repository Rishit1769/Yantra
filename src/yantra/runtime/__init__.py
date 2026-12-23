"""Bounded asynchronous agent execution.

Exports load on first use. Loading them eagerly made ``yantra.storage`` and
``yantra.routing`` fail whenever they were imported before this package.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from yantra.runtime.diagnostics import format_run_result
    from yantra.runtime.engine import (
        DEFAULT_TERMINAL_SETTLEMENT_ALLOWANCE_SECONDS,
        AgentExecutionEngine,
        CancellationToken,
        RunSettlementUncertainError,
    )
    from yantra.runtime.history_supplements import (
        HistorySelection,
        HistorySelectionAuthority,
        HistorySupplementAdapter,
        HistoryWindowReader,
    )
    from yantra.runtime.host import (
        DEFAULT_DATABASE_NAME,
        HostStorage,
        LocalHost,
        LocalHostClosedError,
        LocalHostConfigurationError,
        LocalPersistenceMode,
    )
    from yantra.runtime.models import (
        AgentRunConfig,
        AgentRunResult,
        AgentStep,
        AgentTerminationReason,
        ExecutionTraceEntry,
    )
    from yantra.runtime.supplements import (
        HostSupplementPort,
        SupplementPurpose,
        SupplementRequest,
    )

__all__ = [
    "DEFAULT_DATABASE_NAME",
    "DEFAULT_TERMINAL_SETTLEMENT_ALLOWANCE_SECONDS",
    "AgentExecutionEngine",
    "AgentRunConfig",
    "AgentRunResult",
    "AgentStep",
    "AgentTerminationReason",
    "CancellationToken",
    "ExecutionTraceEntry",
    "HostStorage",
    "HostSupplementPort",
    "HistorySelection",
    "HistorySelectionAuthority",
    "HistorySupplementAdapter",
    "HistoryWindowReader",
    "LocalHost",
    "LocalHostClosedError",
    "LocalHostConfigurationError",
    "LocalPersistenceMode",
    "RunSettlementUncertainError",
    "SupplementPurpose",
    "SupplementRequest",
    "format_run_result",
]

_EXPORTS = {
    "format_run_result": "yantra.runtime.diagnostics",
    "DEFAULT_TERMINAL_SETTLEMENT_ALLOWANCE_SECONDS": "yantra.runtime.engine",
    "AgentExecutionEngine": "yantra.runtime.engine",
    "CancellationToken": "yantra.runtime.engine",
    "RunSettlementUncertainError": "yantra.runtime.engine",
    "HistorySelection": "yantra.runtime.history_supplements",
    "HistorySelectionAuthority": "yantra.runtime.history_supplements",
    "HistorySupplementAdapter": "yantra.runtime.history_supplements",
    "HistoryWindowReader": "yantra.runtime.history_supplements",
    "DEFAULT_DATABASE_NAME": "yantra.runtime.host",
    "HostStorage": "yantra.runtime.host",
    "LocalHost": "yantra.runtime.host",
    "LocalHostClosedError": "yantra.runtime.host",
    "LocalHostConfigurationError": "yantra.runtime.host",
    "LocalPersistenceMode": "yantra.runtime.host",
    "AgentRunConfig": "yantra.runtime.models",
    "AgentRunResult": "yantra.runtime.models",
    "AgentStep": "yantra.runtime.models",
    "AgentTerminationReason": "yantra.runtime.models",
    "ExecutionTraceEntry": "yantra.runtime.models",
    "HostSupplementPort": "yantra.runtime.supplements",
    "SupplementPurpose": "yantra.runtime.supplements",
    "SupplementRequest": "yantra.runtime.supplements",
}


def __getattr__(name: str) -> object:
    module = _EXPORTS.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value: object = getattr(importlib.import_module(module), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
