"""A minimal user-supplied monitor for the LangGraph quickstart."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from agentic_rv import MonitorRequest, MonitorResult
from agentic_rv.models import thaw_json


class ActionPolicyMonitor:
    """Reject selected actions at decision boundaries.

    Agentic-RV serializes requests for one monitor instance, so this ordinary
    counter is safe without locking. A real monitor can keep richer automaton
    or temporal-logic state in exactly the same way.
    """

    def __init__(self, *, blocked_actions: Sequence[str]) -> None:
        self._blocked_actions = frozenset(blocked_actions)
        self._requests_seen = 0

    def evaluate(self, request: MonitorRequest) -> MonitorResult:
        """Return one native verdict for the projected observation."""

        self._requests_seen += 1
        observation = thaw_json(request.observation)
        action = _requested_action(observation)
        rejected = request.decision and action in self._blocked_actions
        return MonitorResult(
            verdict="reject" if rejected else "permit",
            diagnostics={
                "action": action,
                "requests_seen": self._requests_seen,
                "decision": request.decision,
            },
            final=rejected,
        )

    def reset(self) -> None:
        """Restore initial state before a fresh offline replay."""

        self._requests_seen = 0


def create_action_policy_monitor(
    *,
    blocked_actions: Sequence[str],
) -> ActionPolicyMonitor:
    """Factory referenced by ``deployment.yaml``."""

    return ActionPolicyMonitor(blocked_actions=blocked_actions)


def _requested_action(observation: Any) -> str | None:
    if not isinstance(observation, Mapping):
        return None
    payload = observation.get("payload")
    if not isinstance(payload, Mapping):
        return None
    call = payload.get("call")
    if not isinstance(call, Mapping):
        return None

    kwargs = call.get("kwargs")
    if isinstance(kwargs, Mapping):
        action = kwargs.get("action")
        if isinstance(action, str):
            return action

    args = call.get("args")
    if isinstance(args, Sequence) and not isinstance(args, str | bytes) and args:
        action = args[0]
        if isinstance(action, str):
            return action
    return None
