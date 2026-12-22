"""Health reporting built from injected component probes.

Probe exceptions become ``unavailable`` with a generic reason. Reasons are
redacted and home directory paths are collapsed to ``~`` so exported health
JSON never leaks usernames, secrets or tokens.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, cast

from yantra.observability.logging import _redact_value  # pyright: ignore[reportPrivateUsage]

_COMPONENT_NAME = re.compile(r"^[a-z][a-z0-9_]{0,31}$")
_HOME_PATTERN = re.compile(r"(?i)(?:[A-Z]:\\Users\\|/Users/|/home/)[^\\/\s\"']+")
_MAX_REASON_LENGTH = 256


class HealthStatus(StrEnum):
    OK = "ok"
    DEGRADED = "degraded"
    UNAVAILABLE = "unavailable"


ProbeResult = tuple[HealthStatus, str] | HealthStatus
Probe = Callable[[], ProbeResult]


def _sanitize_reason(reason: str) -> str:
    text = cast(str, _redact_value(reason))
    home = os.path.expanduser("~")
    if home and home not in {"~", "/"}:
        text = text.replace(home, "~")
    text = _HOME_PATTERN.sub("~", text)
    text = " ".join(text.split())
    if len(text) > _MAX_REASON_LENGTH:
        text = text[: _MAX_REASON_LENGTH - 3] + "..."
    return text


@dataclass(frozen=True)
class ComponentHealth:
    status: HealthStatus
    reason: str
    checked_at: datetime

    def to_dict(self) -> dict[str, str]:
        return {
            "status": self.status.value,
            "reason": self.reason,
            "checked_at": self.checked_at.isoformat(),
        }


@dataclass(frozen=True)
class HealthReport:
    status: HealthStatus
    components: Mapping[str, ComponentHealth]

    @classmethod
    def from_components(cls, components: Mapping[str, ComponentHealth]) -> HealthReport:
        statuses = {component.status for component in components.values()}
        if HealthStatus.UNAVAILABLE in statuses:
            overall = HealthStatus.UNAVAILABLE
        elif HealthStatus.DEGRADED in statuses:
            overall = HealthStatus.DEGRADED
        else:
            overall = HealthStatus.OK
        return cls(status=overall, components=dict(components))

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "components": {
                name: self.components[name].to_dict() for name in sorted(self.components)
            },
        }

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), sort_keys=True)


class HealthMonitor:
    """Runs injected component probes and builds a redacted HealthReport."""

    def __init__(
        self,
        probes: Mapping[str, Probe],
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        for name in probes:
            if not _COMPONENT_NAME.fullmatch(name):
                raise ValueError(f"invalid component name: {name!r}")
        self._probes = dict(probes)
        self._clock = clock if clock is not None else (lambda: datetime.now(UTC))

    def check(self) -> HealthReport:
        checked_at = self._clock()
        components = {
            name: self._run_probe(self._probes[name], checked_at) for name in sorted(self._probes)
        }
        return HealthReport.from_components(components)

    @staticmethod
    def _run_probe(probe: Probe, checked_at: datetime) -> ComponentHealth:
        try:
            result = probe()
        except Exception as exc:  # noqa: BLE001 - probe failures become generic health
            return ComponentHealth(
                status=HealthStatus.UNAVAILABLE,
                reason=f"probe failed: {type(exc).__name__}",
                checked_at=checked_at,
            )
        if isinstance(result, HealthStatus):
            status = result
            reason = result.value
        else:
            status, reason = result
            if not reason:
                reason = status.value
        return ComponentHealth(
            status=status, reason=_sanitize_reason(reason), checked_at=checked_at
        )


def build_health_report(
    probes: Mapping[str, Probe],
    *,
    clock: Callable[[], datetime] | None = None,
) -> HealthReport:
    return HealthMonitor(probes, clock=clock).check()
