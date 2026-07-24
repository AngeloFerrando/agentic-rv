"""A user-supplied monitor for the custom adapter example."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from agentic_rv import MonitorRequest, MonitorResult
from agentic_rv.models import thaw_json


class ActionMonitor:
    """Reject decision events whose action is configured as blocked."""

    def __init__(self, *, blocked_actions: Sequence[str]) -> None:
        self._blocked_actions = frozenset(blocked_actions)

    def evaluate(self, request: MonitorRequest) -> MonitorResult:
        observation = thaw_json(request.observation)
        action = _action(observation)
        rejected = request.decision and action in self._blocked_actions
        return MonitorResult(
            verdict="reject" if rejected else "permit",
            diagnostics={"action": action},
            final=rejected,
        )


def create_monitor(*, blocked_actions: Sequence[str]) -> ActionMonitor:
    """Construct the monitor referenced by ``deployment.yaml``."""

    return ActionMonitor(blocked_actions=blocked_actions)


def _action(observation: Any) -> str | None:
    if not isinstance(observation, Mapping):
        return None
    payload = observation.get("payload")
    if not isinstance(payload, Mapping):
        return None
    action = payload.get("action")
    return action if isinstance(action, str) else None
