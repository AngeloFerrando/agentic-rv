"""Public exception hierarchy."""

from __future__ import annotations

from typing import Any


class AgenticRVError(Exception):
    """Base class for framework errors."""


class ConfigurationError(AgenticRVError, ValueError):
    """A deployment specification is invalid."""


class ProtocolError(AgenticRVError):
    """A monitor or adapter violated its integration protocol."""


class RuntimeClosedError(AgenticRVError):
    """An operation was submitted after the runtime was closed."""


class InterventionError(AgenticRVError):
    """Base class for control-flow interventions."""

    def __init__(self, message: str, *, event_id: str, details: Any = None) -> None:
        super().__init__(message)
        self.event_id = event_id
        self.details = details


class OperationBlocked(InterventionError):
    """The decision policy blocked a pending operation."""


class OperationPaused(InterventionError):
    """The decision policy paused a pending execution."""


class ApprovalRequired(InterventionError):
    """The decision policy requested human approval."""


class EscalationRequired(InterventionError):
    """The decision policy escalated an operation."""


class ExecutionAborted(InterventionError):
    """The decision policy aborted the local execution."""


class CompensationRequired(InterventionError):
    """The decision policy requested a compensating action."""
