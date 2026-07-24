"""A resettable monitor that exposes replay lifecycle details."""

from __future__ import annotations

from agentic_rv import MonitorRequest, MonitorResult


class ReplayAwareMonitor:
    """Permit events while counting requests since the most recent reset."""

    def __init__(self) -> None:
        self._requests_seen = 0
        self._reset_count = 0

    def reset(self) -> None:
        """Restore initial automaton state before an offline replay."""

        self._requests_seen = 0
        self._reset_count += 1

    def evaluate(self, request: MonitorRequest) -> MonitorResult:
        self._requests_seen += 1
        return MonitorResult(
            verdict="permit",
            diagnostics={
                "offline": request.offline,
                "requests_seen": self._requests_seen,
                "reset_count": self._reset_count,
            },
        )


def create_monitor() -> ReplayAwareMonitor:
    """Construct the monitor referenced by ``deployment.yaml``."""

    return ReplayAwareMonitor()
