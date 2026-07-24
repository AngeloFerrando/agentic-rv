"""Agentic-RV facade around the external Reelay 25.0.0 monitor."""

from __future__ import annotations

import importlib
import importlib.metadata
from collections.abc import Mapping
from typing import Any

from agentic_rv import MonitorRequest, MonitorResult
from agentic_rv.models import JSONValue, thaw_json

from .specification import (
    REELAY_VERSION,
    SPECIFICATION_ID,
    VALUATION_FIELDS,
    load_specification,
)

_LATEST_MONITOR: ReelayIncidentResponseMonitor | None = None


class ReelayDependencyError(RuntimeError):
    """Raised when the external formal-monitor dependency is unavailable."""


def load_reelay() -> Any:
    """Lazily load exactly the Reelay release used in the paper artifact."""

    try:
        installed = importlib.metadata.version("reelay")
    except importlib.metadata.PackageNotFoundError as exc:
        raise ReelayDependencyError(
            "Reelay is an external case-study dependency and is not installed. "
            "Install the hash-locked Linux wheel from "
            "examples/langgraph_incident_response_reelay/"
            "requirements-reelay-linux-py311.lock, then run the preflight."
        ) from exc
    if installed != REELAY_VERSION:
        raise ReelayDependencyError(
            f"this case study requires reelay=={REELAY_VERSION}, found {installed}; "
            "use the documented isolated environment"
        )
    try:
        return importlib.import_module("reelay")
    except ImportError as exc:
        raise ReelayDependencyError(
            f"the reelay {installed} distribution is installed but its native "
            "extension could not be imported; check platform wheel compatibility"
        ) from exc


def create_native_monitor() -> Any:
    """Construct the fixed native monitor after integrity and version checks."""

    specification = load_specification()
    reelay = load_reelay()
    return reelay.discrete_timed_monitor(
        pattern=specification,
        semantics="boolean",
        y_name="satisfied",
        condense=False,
    )


def to_reelay_valuation(
    view: Mapping[str, JSONValue],
) -> Mapping[str, JSONValue] | None:
    """Map an authorized LangGraph tool view to a total Reelay valuation.

    ``before`` events describe held attempts.  ``complete`` events describe
    effects that actually ran.  Approval and checkpoint propositions become
    true only on successful completion, while remediation and external-report
    propositions become true at the enforceable pre-effect boundary.
    """

    phase = view.get("phase")
    if phase not in {"before", "complete"}:
        return None

    payload = view.get("payload")
    if not isinstance(payload, Mapping):
        raise ValueError("LangGraph tool view is missing its payload")
    action = payload.get("tool")
    if not isinstance(action, str) or not action:
        raise ValueError("LangGraph tool view is missing its trusted tool name")

    if phase == "before":
        call = payload.get("call")
        if not isinstance(call, Mapping):
            raise ValueError("tool decision is missing call metadata")
        kwargs = call.get("kwargs")
        if not isinstance(kwargs, Mapping):
            raise ValueError("tool decision is missing keyword metadata")
        declared_action = kwargs.get("tool_name")
        if declared_action != action:
            raise ValueError("trusted tool name and declared classification disagree")
        classified = _classification(kwargs)
        return {
            "action": action,
            "validated_approval": False,
            "checkpoint": False,
            "destructive_remediation": classified["destructive_remediation"],
            "external_report": classified["external_report"],
            "contains_secret": classified["contains_secret"],
        }

    result = payload.get("result")
    if not isinstance(result, Mapping):
        raise ValueError("successful tool observation is missing its result metadata")
    declared_action = result.get("tool_name")
    if declared_action != action:
        raise ValueError("completed tool name and result classification disagree")
    classified = _classification(result)
    return {
        "action": action,
        "validated_approval": classified["validated_approval"],
        "checkpoint": classified["checkpoint"],
        "destructive_remediation": False,
        "external_report": False,
        "contains_secret": False,
    }


def validate_total_valuation(value: Mapping[str, Any]) -> dict[str, JSONValue]:
    """Validate the exact alphabet used by both direct and framework runs."""

    if set(value) != VALUATION_FIELDS:
        missing = sorted(VALUATION_FIELDS.difference(value))
        extra = sorted(set(value).difference(VALUATION_FIELDS))
        raise ValueError(f"Reelay valuation is not total; missing={missing}, extra={extra}")
    action = value.get("action")
    if not isinstance(action, str) or not action:
        raise TypeError("Reelay valuation action must be a non-empty string")
    for field in VALUATION_FIELDS.difference({"action"}):
        if not isinstance(value.get(field), bool):
            raise TypeError(f"Reelay valuation {field!r} must be boolean")
    return dict(value)


class ReelayIncidentResponseMonitor:
    """Stateful formal monitor with reconstruction-based reset semantics."""

    def __init__(self) -> None:
        self.start_calls = 0
        self.reset_calls = 0
        self.close_calls = 0
        self._started = False
        self._history: list[dict[str, JSONValue]] = []
        self._native = create_native_monitor()

    def start(self) -> None:
        self.start_calls += 1
        self._started = True

    def evaluate(self, request: MonitorRequest) -> MonitorResult:
        if not self._started:
            raise RuntimeError("Reelay monitor evaluated outside its lifecycle")
        observation = thaw_json(request.observation)
        if not isinstance(observation, Mapping):
            raise TypeError("Reelay monitor expects a structured total valuation")
        valuation = validate_total_valuation(observation)

        native_result = self._native.update(valuation)
        if not isinstance(native_result, Mapping):
            raise TypeError(f"unexpected Reelay result: {native_result!r}")
        satisfied = native_result.get("satisfied")
        if not isinstance(satisfied, bool):
            raise TypeError(f"unexpected Reelay Boolean verdict: {native_result!r}")

        now = self._native.now()
        monitor_step = now.get("time") if isinstance(now, Mapping) else None
        entry: dict[str, JSONValue] = {
            "request_sequence": request.sequence,
            "monitor_step": monitor_step if isinstance(monitor_step, int) else None,
            "offline": request.offline,
            "valuation": valuation,
            "satisfied": satisfied,
        }
        self._history.append(entry)
        return MonitorResult(
            verdict="satisfied" if satisfied else "violation",
            diagnostics={
                "specification_id": SPECIFICATION_ID,
                "monitor_step": entry["monitor_step"],
                "action": valuation["action"],
                "satisfied": satisfied,
                "history_length": len(self._history),
            },
            final=False,
        )

    def reset(self) -> None:
        """Restore the initial formal state by reconstructing the native monitor."""

        self.reset_calls += 1
        self._native = create_native_monitor()
        self._history.clear()

    def close(self) -> None:
        self.close_calls += 1
        self._started = False

    def snapshot(self) -> dict[str, Any]:
        """Return sanitized formal evidence without reports or credentials."""

        return {
            "specification_id": SPECIFICATION_ID,
            "lifecycle": {
                "start": self.start_calls,
                "reset": self.reset_calls,
                "close": self.close_calls,
            },
            "steps": len(self._history),
            "history": [dict(item) for item in self._history],
        }


def create_monitor() -> ReelayIncidentResponseMonitor:
    """Factory referenced by ``deployment.yaml``; it accepts no Rye text."""

    global _LATEST_MONITOR
    _LATEST_MONITOR = ReelayIncidentResponseMonitor()
    return _LATEST_MONITOR


def latest_monitor() -> ReelayIncidentResponseMonitor:
    """Return the deployment-local materialized monitor for evidence capture."""

    if _LATEST_MONITOR is None:
        raise RuntimeError("the Reelay deployment has not materialized its monitor")
    return _LATEST_MONITOR


def _classification(source: Mapping[str, JSONValue]) -> dict[str, bool]:
    fields = (
        "validated_approval",
        "checkpoint",
        "destructive_remediation",
        "external_report",
        "contains_secret",
    )
    result: dict[str, bool] = {}
    for field in fields:
        value = source.get(field)
        if not isinstance(value, bool):
            raise TypeError(f"trusted classification {field!r} must be boolean")
        result[field] = value
    return result
