"""Small deterministic monitors and an advisory sink used by the example."""

from __future__ import annotations

import asyncio
import threading
from collections.abc import Mapping
from typing import Any

from agentic_rv import CanonicalEvent, Decision, MonitorRequest, MonitorResult

_ADVISORY_LOCK = threading.Lock()
_ADVISORIES: list[dict[str, Any]] = []


class StaticVerdictMonitor:
    """Return one configured verdict, or deliberately raise an error."""

    def __init__(self, *, verdict: str, fail: bool) -> None:
        self._verdict = verdict
        self._fail = fail

    def evaluate(self, request: MonitorRequest) -> MonitorResult:
        if self._fail:
            raise RuntimeError("deliberate monitor failure")
        return MonitorResult(
            verdict=self._verdict,
            diagnostics={"implementation": "sync-def", "decision": request.decision},
        )


class DelayedVerdictMonitor:
    """Return one configured verdict from an ``async def`` implementation."""

    def __init__(self, *, verdict: str, delay_ms: int) -> None:
        self._verdict = verdict
        self._delay_seconds = delay_ms / 1000

    async def evaluate(self, request: MonitorRequest) -> MonitorResult:
        await asyncio.sleep(self._delay_seconds)
        return MonitorResult(
            verdict=self._verdict,
            diagnostics={"implementation": "async-def", "decision": request.decision},
        )


def create_monitor(
    *,
    verdict: str,
    fail: bool = False,
    delay_ms: int = 0,
) -> StaticVerdictMonitor | DelayedVerdictMonitor:
    """Factory referenced by the three deployment files."""

    if verdict not in {"permit", "reject"}:
        raise ValueError("verdict must be 'permit' or 'reject'")
    if delay_ms < 0:
        raise ValueError("delay_ms must not be negative")
    if fail and delay_ms:
        raise ValueError("the demonstration monitor cannot both fail and delay")
    if delay_ms:
        return DelayedVerdictMonitor(verdict=verdict, delay_ms=delay_ms)
    return StaticVerdictMonitor(verdict=verdict, fail=fail)


def decision_events_only(view: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Suppress tool completion observations before monitor invocation."""

    if view.get("classification") != "decision" or view.get("phase") != "before":
        return None
    return view


def handle_advisory(event: CanonicalEvent, decision: Decision) -> None:
    """Record a post-hoc decision without trying to change completed control flow."""

    with _ADVISORY_LOCK:
        _ADVISORIES.append(
            {
                "event_id": event.event_id,
                "event_kind": event.kind,
                "reaction": decision.reaction.value,
                "monitor_ids": [response.monitor_id for response in decision.responses],
                "response_late": [response.late for response in decision.responses],
                "reason": decision.reason,
            }
        )


def reset_advisories() -> None:
    """Clear example-local state before one named scenario."""

    with _ADVISORY_LOCK:
        _ADVISORIES.clear()


def advisory_snapshot() -> list[dict[str, Any]]:
    """Return a copy safe for display after the runtime has been flushed."""

    with _ADVISORY_LOCK:
        return [dict(item) for item in _ADVISORIES]
