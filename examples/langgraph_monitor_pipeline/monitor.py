"""A stateful monitor and post-projection abstraction for the example."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from agentic_rv import MonitorRequest, MonitorResult
from agentic_rv.models import JSONValue, thaw_json

_LATEST_MONITOR: StatefulWorkflowMonitor | None = None


def to_workflow_symbol(
    view: Mapping[str, JSONValue],
) -> Mapping[str, JSONValue] | None:
    """Turn an authorized, redacted event view into one monitor symbol.

    Returning ``None`` is the framework's epsilon/no-symbol convention. This
    example ignores post-call observations and health checks.
    """

    if view.get("classification") != "decision" or view.get("phase") != "before":
        return None

    kwargs = _tool_kwargs(view)
    action = kwargs.get("action")
    if action == "health_check":
        return None
    if not isinstance(action, str):
        return None

    actor_fingerprint = kwargs.get("actor_email")
    credential = kwargs.get("api_token")
    return {
        "symbol": f"tool:{action}",
        "action": action,
        "actor_fingerprint": actor_fingerprint,
        "credential": credential,
        "internal_note_present": "internal_note" in kwargs,
    }


class StatefulWorkflowMonitor:
    """Require a read before export while recording a serial event prefix."""

    def __init__(
        self,
        *,
        prerequisite_action: str,
        protected_action: str,
    ) -> None:
        self.prerequisite_action = prerequisite_action
        self.protected_action = protected_action
        self.start_calls = 0
        self.reset_calls = 0
        self.close_calls = 0
        self._started = False
        self._prerequisite_seen = False
        self._observations: list[dict[str, Any]] = []

    def start(self) -> None:
        """Initialize resources before the first monitor request."""

        self.start_calls += 1
        self._started = True

    def evaluate(self, request: MonitorRequest) -> MonitorResult:
        """Advance the prefix state and return a native verdict."""

        if not self._started:
            raise RuntimeError("monitor evaluated outside its lifecycle")

        observation = thaw_json(request.observation)
        if not isinstance(observation, Mapping):
            raise TypeError("workflow monitor expects a structured symbol")
        captured = dict(observation)
        self._observations.append(captured)

        action = captured.get("action")
        prerequisite_seen_before = self._prerequisite_seen
        if action == self.prerequisite_action:
            self._prerequisite_seen = True

        rejected = action == self.protected_action and not prerequisite_seen_before
        return MonitorResult(
            verdict="deny" if rejected else "ok",
            diagnostics={
                "symbol": captured.get("symbol"),
                "prerequisite_seen_before": prerequisite_seen_before,
                "requests_seen": len(self._observations),
            },
            final=rejected,
        )

    def reset(self) -> None:
        """Restore the initial prefix state before replay or a fresh run."""

        self.reset_calls += 1
        self._prerequisite_seen = False
        self._observations.clear()

    def close(self) -> None:
        """Release resources during bounded runtime shutdown."""

        self.close_calls += 1
        self._started = False

    def snapshot(self) -> dict[str, Any]:
        """Return deterministic demonstration state without exposing raw inputs."""

        return {
            "lifecycle": {
                "start": self.start_calls,
                "reset": self.reset_calls,
                "close": self.close_calls,
            },
            "requests_seen": len(self._observations),
            "prerequisite_seen": self._prerequisite_seen,
            "observations": [dict(item) for item in self._observations],
        }


def create_workflow_monitor(
    *,
    prerequisite_action: str,
    protected_action: str,
) -> StatefulWorkflowMonitor:
    """Factory referenced by ``deployment.yaml``."""

    global _LATEST_MONITOR
    _LATEST_MONITOR = StatefulWorkflowMonitor(
        prerequisite_action=prerequisite_action,
        protected_action=protected_action,
    )
    return _LATEST_MONITOR


def latest_monitor() -> StatefulWorkflowMonitor:
    """Expose this example's materialized monitor for demonstration assertions."""

    if _LATEST_MONITOR is None:
        raise RuntimeError("the deployment has not materialized its monitor")
    return _LATEST_MONITOR


def _tool_kwargs(view: Mapping[str, JSONValue]) -> Mapping[str, JSONValue]:
    payload = view.get("payload")
    if not isinstance(payload, Mapping):
        return {}
    call = payload.get("call")
    if not isinstance(call, Mapping):
        return {}
    kwargs = call.get("kwargs")
    return kwargs if isinstance(kwargs, Mapping) else {}
