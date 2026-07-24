"""A tiny user-supplied monitor for the in-process MCP example.

The monitor knows nothing about the MCP SDK. It consumes the projected,
framework-independent observation selected in ``deployment.yaml``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from agentic_rv import MonitorRequest, MonitorResult
from agentic_rv.models import thaw_json


class MCPToolDenylistMonitor:
    """Reject calls to configured MCP tool names."""

    def __init__(self, *, blocked_tools: Sequence[str]) -> None:
        self._blocked_tools = frozenset(blocked_tools)
        self._requests_seen = 0

    def reset(self) -> None:
        """Reset state before an offline replay."""

        self._requests_seen = 0

    def evaluate(self, request: MonitorRequest) -> MonitorResult:
        """Return the monitor's native ``permit`` or ``reject`` verdict."""

        self._requests_seen += 1
        observation = thaw_json(request.observation)
        if not isinstance(observation, Mapping):
            raise TypeError("the MCP monitor requires a structured observation")

        tool_name = _tool_name(observation)
        rejected = tool_name in self._blocked_tools
        return MonitorResult(
            verdict="reject" if rejected else "permit",
            diagnostics={
                "tool_name": tool_name,
                "requests_seen": self._requests_seen,
            },
            final=rejected,
        )


def create_tool_monitor(*, blocked_tools: Sequence[str]) -> MCPToolDenylistMonitor:
    """Factory referenced by ``deployment.yaml``."""

    return MCPToolDenylistMonitor(blocked_tools=blocked_tools)


def _tool_name(observation: Mapping[str, Any]) -> str | None:
    payload = observation.get("payload")
    if not isinstance(payload, Mapping):
        return None
    name = payload.get("name")
    return name if isinstance(name, str) else None
