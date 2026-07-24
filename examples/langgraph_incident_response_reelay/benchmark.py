"""Reusable direct-monitor hooks for the repository's quantitative harness.

This module deliberately contains no timing loop or result aggregation.  The
general evaluation harness owns warm-up, repetitions, randomization, and output
formats; this case study supplies the exact same native monitor and valuation
alphabet used behind Agentic-RV.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from .monitor import (
    ReelayIncidentResponseMonitor,
    create_monitor,
    create_native_monitor,
    validate_total_valuation,
)
from .preflight import valuation


def direct_monitor_factory() -> Any:
    """Return a fresh native Reelay monitor for direct-update baselines."""

    return create_native_monitor()


def framework_monitor_factory() -> ReelayIncidentResponseMonitor:
    """Return the identical monitor behind its Agentic-RV protocol facade."""

    return create_monitor()


def direct_update(native_monitor: Any, raw: Mapping[str, Any]) -> bool:
    """Apply one validated total valuation and return its Boolean verdict."""

    result = native_monitor.update(validate_total_valuation(raw))
    value = result.get("satisfied")
    if not isinstance(value, bool):
        raise TypeError(f"unexpected Reelay direct verdict: {result!r}")
    return value


__all__ = [
    "direct_monitor_factory",
    "direct_update",
    "framework_monitor_factory",
    "valuation",
]
